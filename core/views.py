from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LoginView
from django.conf import settings
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.middleware.csrf import get_token
from django.utils.decorators import method_decorator

import re
import psycopg2
from psycopg2 import sql

from .forms import LoginForm, RegisterForm
from .permissions import get_user_governance_level, get_user_location_context
from .location_data import get_district_id


def _format_column_names(columns):
    """Replace underscores with spaces in column names for display."""
    return [col.replace("_", " ") for col in columns]


def _get_location_filter_clause(user, table_columns=None):
    """
    Build WHERE clause from user's governance level and registered location.
    - aww users are filtered by awc_code/awc_id
    - mandal users are filtered by mandal_id/mandal
    - other users fall back to district_id/district when district is available
    Returns: (where_clause_sql, where_params)
    """
    profile = user.profile if hasattr(user, "profile") else None
    if not profile:
        return "", []

    def _pick_column(*candidates):
        if table_columns:
            for candidate in candidates:
                if candidate in table_columns:
                    return candidate
        return candidates[0]

    if profile.governance_level == "aww":
        awc_value = (profile.anganwadi_centre or "").strip()
        if not awc_value:
            # Fail closed for AWW users without a mapped centre id.
            return "1 = 0", []
        awc_value = awc_value.upper()
        if awc_value.startswith("AWW_"):
            awc_value = "AWS_" + awc_value[4:]
        awc_column = _pick_column("awc_code", "awc_id")
        where_clause = f"REPLACE(UPPER(TRIM({awc_column})), 'AWW_', 'AWS_') = %s"
        return where_clause, [awc_value]

    if profile.governance_level == "sector" and profile.sector_name:
        sector_value = profile.sector_name.strip()
        sector_column = _pick_column("sector_id", "sector_name", "sector")
        if table_columns and sector_column in table_columns:
            where_clause = f"LOWER(TRIM({sector_column})) = LOWER(TRIM(%s))"
            return where_clause, [sector_value]

    if profile.governance_level == "mandal" and profile.mandal_name:
        mandal_value = profile.mandal_name.strip()
        if mandal_value.lower().endswith(" mandal"):
            mandal_value = mandal_value[: -len(" mandal")].strip()
        mandal_column = _pick_column("mandal_id", "mandal")
        where_clause = f"LOWER(TRIM({mandal_column})) = LOWER(TRIM(%s))"
        return where_clause, [mandal_value]

    if profile.governance_level == "state":
        # State users should always see all registered children.
        return "", []

    if profile.district_name:
        district_column = _pick_column("district_id", "district")
        where_clause = f"{district_column} = %s"
        return where_clause, [profile.district_name]

    return "", []


def _format_date_columns(columns, rows):
    """Format date columns to show only date part (YYYY-MM-DD)."""
    # Find indices of date-related columns
    date_column_indices = []
    for i, col in enumerate(columns):
        if 'date' in col.lower():
            date_column_indices.append(i)
    
    if not date_column_indices:
        return rows
    
    formatted_rows = []
    for row in rows:
        row_list = list(row)
        for idx in date_column_indices:
            if row_list[idx] and isinstance(row_list[idx], str):
                # Extract just the date part (first 10 chars: YYYY-MM-DD)
                row_list[idx] = row_list[idx][:10]
        formatted_rows.append(tuple(row_list))
    
    return formatted_rows


def _normalize_awc_code(awc_code):
    """Normalize AWW/AWS prefixes to a single AWS_* representation."""
    normalized = (awc_code or "").strip().upper()
    if normalized.startswith("AWW_"):
        normalized = "AWS_" + normalized[4:]
    return normalized


def _normalize_mandal_name(mandal_name):
    """Normalize mandal labels so 'XYZ mandal' and 'XYZ' are treated the same."""
    normalized = (mandal_name or "").strip()
    if normalized.lower().endswith(" mandal"):
        normalized = normalized[: -len(" mandal")].strip()
    return normalized


def _mandal_key(mandal_name):
    """Stable key used for mandal query-string options."""
    return _normalize_mandal_name(mandal_name).lower()


def _normalize_district_name(district_name):
    """Normalize district labels."""
    return (district_name or "").strip()


def _district_key(district_name):
    """Stable key used for district query-string options."""
    return _normalize_district_name(district_name).lower()


def _display_awc_code(awc_code):
    """Convert stored AWS_* codes to user-facing AWW_* labels."""
    display_value = _normalize_awc_code(awc_code)
    if display_value.startswith("AWS_"):
        display_value = "AWW_" + display_value[4:]
    return display_value


def _format_completion_percent(value):
    """Format completion value as a rounded percentage string (e.g. 100%)."""
    if value is None:
        return None
    if isinstance(value, str):
        text_value = value.strip()
        if not text_value:
            return None
        if text_value.endswith("%"):
            return text_value
        try:
            numeric_value = float(text_value)
            return f"{int(round(numeric_value))}%"
        except ValueError:
            return text_value
    try:
        numeric_value = float(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{int(round(numeric_value))}%"


def _shape_improvement_rows(columns, rows):
    """
    Normalize improvement table output to:
    child_id, AWW_CODE, improvement_status, completion(%)
    """
    if not columns:
        return columns, rows

    normalized_columns = [str(col).strip().lower().replace("_", " ") for col in columns]
    index_by_name = {name: idx for idx, name in enumerate(normalized_columns)}

    child_idx = index_by_name.get("child id")
    status_idx = index_by_name.get("improvement status")
    completion_idx = index_by_name.get("completion")
    aww_idx = index_by_name.get("aww code")
    if aww_idx is None:
        aww_idx = index_by_name.get("awc code")

    if child_idx is None or status_idx is None or completion_idx is None or aww_idx is None:
        return columns, rows

    shaped_rows = []
    for row in rows:
        row_values = list(row)
        aww_value = row_values[aww_idx]
        completion_value = _format_completion_percent(row_values[completion_idx])
        shaped_rows.append(
            (
                row_values[child_idx],
                _display_awc_code(aww_value) if aww_value is not None else None,
                row_values[status_idx],
                completion_value,
            )
        )

    shaped_columns = ["child id", "AWW_CODE", "improvement status", "completion"]
    return shaped_columns, shaped_rows


def _append_where_condition(where_clause, where_params, extra_clause, extra_params):
    """Combine SQL WHERE fragments and parameters."""
    if where_clause:
        combined_clause = f"({where_clause}) AND ({extra_clause})"
    else:
        combined_clause = extra_clause
    combined_params = list(where_params or []) + list(extra_params or [])
    return combined_clause, combined_params


def _qualify_location_filter_columns(where_clause, table_ref):
    """
    Qualify unqualified location columns (for joined queries) to avoid
    ambiguous-column SQL errors.
    """
    if not where_clause or not table_ref:
        return where_clause

    location_columns = (
        "awc_code",
        "awc_id",
        "district_id",
        "district",
        "mandal_id",
        "mandal",
        "sector_id",
        "sector_name",
        "sector",
    )
    qualified_clause = where_clause
    for column in location_columns:
        # Match bare identifiers only; skip already qualified forms like child_profile.awc_code.
        pattern = rf"(?<![\w.]){re.escape(column)}(?![\w])"
        qualified_clause = re.sub(pattern, f"{table_ref}.{column}", qualified_clause)
    return qualified_clause


@method_decorator(ensure_csrf_cookie, name="dispatch")
@method_decorator(never_cache, name="dispatch")
class UserLoginView(LoginView):
    template_name = "core/login.html"
    authentication_form = LoginForm
    redirect_authenticated_user = True


@ensure_csrf_cookie
@never_cache
def register_view(request):
    # Force token creation so middleware always sends the CSRF cookie.
    get_token(request)
    if request.user.is_authenticated:
        return redirect("dashboard")

    if request.method == "POST":
        form = RegisterForm(request.POST)
        if form.is_valid():
            user = form.save()
            login(request, user)
            return redirect("dashboard")
    else:
        form = RegisterForm()

    return render(request, "core/register.html", {"form": form})


def _build_dashboard_context(request):
    profile_columns = []
    profile_rows = []
    profile_error = None
    minimal_columns = []
    minimal_rows = []
    minimal_error = None
    registered_columns = []
    registered_rows = []
    registered_error = None
    delay_columns = []
    delay_rows = []
    delay_error = None
    neuro_columns = []
    neuro_rows = []
    neuro_error = None
    nutrition_columns = []
    nutrition_rows = []
    nutrition_error = None
    improvement_columns = []
    improvement_rows = []
    improvement_error = None
    registered_children_count = "-"
    governance_level = get_user_governance_level(request.user)
    show_child_profile_table = governance_level == "aww"
    show_child_delay_summary = governance_level == "aww"
    show_child_neuro_summary = governance_level == "aww"
    show_child_nutrition_summary = governance_level == "aww"
    show_child_improvement_summary = governance_level in {"aww", "mandal", "district", "state"}
    show_sector_anganwadi_selector = governance_level == "sector"
    show_mandal_anganwadi_selector = governance_level == "mandal"
    show_district_mandal_selector = governance_level == "district"
    show_district_anganwadi_selector = governance_level == "district"
    show_state_district_selector = governance_level == "state"
    show_state_mandal_selector = governance_level == "state"
    show_state_anganwadi_selector = governance_level == "state"
    sector_anganwadis = []
    sector_anganwadi_error = None
    sector_anganwadi_count = 0
    mandal_anganwadis = []
    mandal_anganwadi_error = None
    mandal_anganwadi_count = 0
    district_mandals = []
    district_mandal_error = None
    district_mandal_count = 0
    district_anganwadis = []
    district_anganwadi_error = None
    district_anganwadi_count = 0
    state_districts = []
    state_district_error = None
    state_district_count = 0
    state_mandals = []
    state_mandal_error = None
    state_mandal_count = 0
    state_anganwadis = []
    state_anganwadi_error = None
    state_anganwadi_count = 0
    selected_state_district = ""
    selected_state_district_display = ""
    selected_state_district_filter_value = ""
    selected_state_mandal = ""
    selected_state_mandal_display = ""
    selected_state_mandal_filter_value = ""
    selected_district_mandal = ""
    selected_district_mandal_display = ""
    selected_district_mandal_filter_value = ""
    selected_anganwadi = ""
    selected_anganwadi_display = ""

    # Get role-aware location filter for logged-in user (set after table introspection)
    where_clause = ""
    where_params = []
    table_where_clause = ""
    table_where_params = []

    if (
        show_sector_anganwadi_selector
        or show_mandal_anganwadi_selector
        or show_district_anganwadi_selector
        or show_state_anganwadi_selector
    ):
        selected_anganwadi = _normalize_awc_code(request.GET.get("anganwadi", ""))
    if show_district_mandal_selector:
        selected_district_mandal = _mandal_key(request.GET.get("mandal", ""))
    if show_state_district_selector:
        selected_state_district = _district_key(request.GET.get("district", ""))
    if show_state_mandal_selector:
        selected_state_mandal = _mandal_key(request.GET.get("mandal", ""))
    use_minimal_table_for_registered = not show_child_profile_table

    try:
        db_settings = settings.CHILD_PROFILE_DB
        with psycopg2.connect(
            host=db_settings["HOST"],
            port=db_settings["PORT"],
            dbname=db_settings["NAME"],
            user=db_settings["USER"],
            password=db_settings["PASSWORD"],
            connect_timeout=5,
        ) as conn:
            with conn.cursor() as cursor:
                primary_table = db_settings.get("TABLE", "child_profile")
                primary_table_columns = _get_table_columns(cursor, primary_table)
                where_clause, where_params = _get_location_filter_clause(
                    request.user,
                    table_columns=primary_table_columns,
                )
                table_where_clause = where_clause
                table_where_params = where_params
                district_column = "district_id" if "district_id" in primary_table_columns else ("district" if "district" in primary_table_columns else "")
                mandal_column = "mandal_id" if "mandal_id" in primary_table_columns else ("mandal" if "mandal" in primary_table_columns else "")
                awc_column = "awc_code" if "awc_code" in primary_table_columns else ("awc_id" if "awc_id" in primary_table_columns else "")

                if show_sector_anganwadi_selector:
                    sector_anganwadis, sector_anganwadi_error = _fetch_mandal_anganwadi_summary(
                        cursor,
                        primary_table,
                        where_clause=where_clause,
                        where_params=where_params,
                    )
                    sector_anganwadi_count = len(sector_anganwadis)
                    available_anganwadi_codes = {row["code"] for row in sector_anganwadis}
                    if selected_anganwadi and selected_anganwadi not in available_anganwadi_codes:
                        selected_anganwadi = ""
                    if selected_anganwadi:
                        selected_anganwadi_display = _display_awc_code(selected_anganwadi)
                        if awc_column:
                            table_where_clause, table_where_params = _append_where_condition(
                                where_clause,
                                where_params,
                                f"REPLACE(UPPER(TRIM(child_profile.{awc_column})), 'AWW_', 'AWS_') = %s",
                                [selected_anganwadi],
                            )
                        else:
                            selected_anganwadi = ""
                            selected_anganwadi_display = ""
                            sector_anganwadi_error = f'Column "awc_code" was not found in table "{primary_table}".'

                if show_mandal_anganwadi_selector:
                    mandal_anganwadis, mandal_anganwadi_error = _fetch_mandal_anganwadi_summary(
                        cursor,
                        primary_table,
                        where_clause=where_clause,
                        where_params=where_params,
                    )
                    mandal_anganwadi_count = len(mandal_anganwadis)
                    available_anganwadi_codes = {row["code"] for row in mandal_anganwadis}
                    if selected_anganwadi and selected_anganwadi not in available_anganwadi_codes:
                        selected_anganwadi = ""
                    if selected_anganwadi:
                        selected_anganwadi_display = _display_awc_code(selected_anganwadi)
                        if awc_column:
                            table_where_clause, table_where_params = _append_where_condition(
                                where_clause,
                                where_params,
                                f"REPLACE(UPPER(TRIM(child_profile.{awc_column})), 'AWW_', 'AWS_') = %s",
                                [selected_anganwadi],
                            )
                        else:
                            selected_anganwadi = ""
                            selected_anganwadi_display = ""
                            mandal_anganwadi_error = f'Column "awc_code" was not found in table "{primary_table}".'

                if show_district_mandal_selector:
                    district_mandals, district_mandal_error = _fetch_district_mandal_summary(
                        cursor,
                        primary_table,
                        where_clause=where_clause,
                        where_params=where_params,
                    )
                    district_mandal_count = len(district_mandals)
                    mandal_by_key = {row["code"]: row for row in district_mandals}
                    if selected_district_mandal and selected_district_mandal not in mandal_by_key:
                        selected_district_mandal = ""

                    if selected_district_mandal:
                        selected_mandal_row = mandal_by_key[selected_district_mandal]
                        selected_district_mandal_display = selected_mandal_row["display_name"]
                        selected_district_mandal_filter_value = selected_mandal_row["filter_value"]
                        if mandal_column:
                            table_where_clause, table_where_params = _append_where_condition(
                                table_where_clause,
                                table_where_params,
                                f"LOWER(TRIM(child_profile.{mandal_column})) = LOWER(TRIM(%s))",
                                [selected_district_mandal_filter_value],
                            )
                        else:
                            selected_district_mandal = ""
                            selected_district_mandal_display = ""
                            selected_district_mandal_filter_value = ""
                            district_mandal_error = f'Column "mandal" was not found in table "{primary_table}".'

                    if selected_district_mandal:
                        district_anganwadi_where_clause = table_where_clause
                        district_anganwadi_where_params = table_where_params
                        district_anganwadis, district_anganwadi_error = _fetch_mandal_anganwadi_summary(
                            cursor,
                            primary_table,
                            where_clause=district_anganwadi_where_clause,
                            where_params=district_anganwadi_where_params,
                        )
                        district_anganwadi_count = len(district_anganwadis)
                        available_district_anganwadi_codes = {row["code"] for row in district_anganwadis}
                        if selected_anganwadi and selected_anganwadi not in available_district_anganwadi_codes:
                            selected_anganwadi = ""
                        if selected_anganwadi:
                            selected_anganwadi_display = _display_awc_code(selected_anganwadi)
                            if awc_column:
                                table_where_clause, table_where_params = _append_where_condition(
                                    table_where_clause,
                                    table_where_params,
                                    f"REPLACE(UPPER(TRIM(child_profile.{awc_column})), 'AWW_', 'AWS_') = %s",
                                    [selected_anganwadi],
                                )
                            else:
                                selected_anganwadi = ""
                                selected_anganwadi_display = ""
                                district_anganwadi_error = f'Column "awc_code" was not found in table "{primary_table}".'
                    else:
                        selected_anganwadi = ""
                        selected_anganwadi_display = ""

                if show_state_district_selector:
                    state_districts, state_district_error = _fetch_state_district_summary(
                        cursor,
                        primary_table,
                        where_clause=where_clause,
                        where_params=where_params,
                    )
                    state_district_count = len(state_districts)
                    district_by_key = {row["code"]: row for row in state_districts}
                    if selected_state_district and selected_state_district not in district_by_key:
                        selected_state_district = ""

                    if selected_state_district:
                        selected_district_row = district_by_key[selected_state_district]
                        selected_state_district_display = selected_district_row["display_name"]
                        selected_state_district_filter_value = selected_district_row["filter_value"]
                        if district_column:
                            table_where_clause, table_where_params = _append_where_condition(
                                table_where_clause,
                                table_where_params,
                                f"LOWER(TRIM(child_profile.{district_column})) = LOWER(TRIM(%s))",
                                [selected_state_district_filter_value],
                            )
                        else:
                            selected_state_district = ""
                            selected_state_district_display = ""
                            selected_state_district_filter_value = ""
                            state_district_error = f'Column "district" was not found in table "{primary_table}".'

                    if selected_state_district:
                        state_mandal_where_clause = table_where_clause
                        state_mandal_where_params = table_where_params
                        state_mandals, state_mandal_error = _fetch_district_mandal_summary(
                            cursor,
                            primary_table,
                            where_clause=state_mandal_where_clause,
                            where_params=state_mandal_where_params,
                        )
                        state_mandal_count = len(state_mandals)
                        state_mandal_by_key = {row["code"]: row for row in state_mandals}
                        if selected_state_mandal and selected_state_mandal not in state_mandal_by_key:
                            selected_state_mandal = ""

                        if selected_state_mandal:
                            selected_mandal_row = state_mandal_by_key[selected_state_mandal]
                            selected_state_mandal_display = selected_mandal_row["display_name"]
                            selected_state_mandal_filter_value = selected_mandal_row["filter_value"]
                            if mandal_column:
                                table_where_clause, table_where_params = _append_where_condition(
                                    table_where_clause,
                                    table_where_params,
                                    f"LOWER(TRIM(child_profile.{mandal_column})) = LOWER(TRIM(%s))",
                                    [selected_state_mandal_filter_value],
                                )
                            else:
                                selected_state_mandal = ""
                                selected_state_mandal_display = ""
                                selected_state_mandal_filter_value = ""
                                state_mandal_error = f'Column "mandal" was not found in table "{primary_table}".'
                        if selected_state_mandal:
                            state_anganwadi_where_clause = table_where_clause
                            state_anganwadi_where_params = table_where_params
                            state_anganwadis, state_anganwadi_error = _fetch_mandal_anganwadi_summary(
                                cursor,
                                primary_table,
                                where_clause=state_anganwadi_where_clause,
                                where_params=state_anganwadi_where_params,
                            )
                            state_anganwadi_count = len(state_anganwadis)
                            available_state_anganwadi_codes = {row["code"] for row in state_anganwadis}
                            if selected_anganwadi and selected_anganwadi not in available_state_anganwadi_codes:
                                selected_anganwadi = ""
                            if selected_anganwadi:
                                selected_anganwadi_display = _display_awc_code(selected_anganwadi)
                                if awc_column:
                                    table_where_clause, table_where_params = _append_where_condition(
                                        table_where_clause,
                                        table_where_params,
                                        f"REPLACE(UPPER(TRIM(child_profile.{awc_column})), 'AWW_', 'AWS_') = %s",
                                        [selected_anganwadi],
                                    )
                                else:
                                    selected_anganwadi = ""
                                    selected_anganwadi_display = ""
                                    state_anganwadi_error = f'Column "awc_code" was not found in table "{primary_table}".'
                    else:
                        selected_state_mandal = ""
                        selected_state_mandal_display = ""
                        selected_anganwadi = ""
                        selected_anganwadi_display = ""

                profile_columns, profile_rows, profile_error = _fetch_table_data(
                    cursor,
                    primary_table,
                    db_settings.get("LIMIT", 100),
                    where_clause=table_where_clause,
                    where_params=table_where_params,
                )
                if not profile_error:
                    registered_children_count = _fetch_scope_children_count(
                        cursor,
                        primary_table,
                        where_clause=table_where_clause,
                        where_params=table_where_params,
                    )
                minimal_columns, minimal_rows, minimal_error = _fetch_table_data(
                    cursor,
                    db_settings.get("MIN_TABLE", "child_profile_minimal"),
                    db_settings.get("LIMIT", 100),
                    where_clause=table_where_clause,
                    where_params=table_where_params,
                )
                if (
                    use_minimal_table_for_registered
                    and minimal_error
                    and "was not found in PostgreSQL" in minimal_error
                ):
                    # Fallback: when the minimal table is absent, show child_profile data.
                    use_minimal_table_for_registered = False
                    minimal_columns = profile_columns
                    minimal_rows = profile_rows
                    minimal_error = profile_error

                if not minimal_error and use_minimal_table_for_registered:
                    # Keep table source selection behaviour, but child count stays based on primary table.
                    pass
                if show_child_delay_summary:
                    delay_columns, delay_rows, delay_error = _fetch_table_data(
                        cursor,
                        db_settings.get("DELAY_TABLE", "developmental_risk_score"),
                        db_settings.get("LIMIT", 100),
                        where_clause=where_clause,
                        where_params=where_params,
                    )
                if show_child_neuro_summary:
                    neuro_columns, neuro_rows, neuro_error = _fetch_table_data(
                        cursor,
                        db_settings.get("NEURO_LOGICAL_RISK_TABLE", "neuro_logical_risk"),
                        db_settings.get("LIMIT", 100),
                        where_clause=where_clause,
                        where_params=where_params,
                    )
                if show_child_nutrition_summary:
                    nutrition_table_name = db_settings.get("NUTRITION_TABLE", "nutrition_result")
                    nutrition_table_candidates = [
                        nutrition_table_name,
                        "nutrition_result",
                        "nutrtion_score",
                        "nutrition",
                    ]
                    attempted_tables = set()
                    for table_candidate in nutrition_table_candidates:
                        table_key = (table_candidate or "").strip().lower()
                        if not table_key or table_key in attempted_tables:
                            continue
                        attempted_tables.add(table_key)
                        nutrition_columns, nutrition_rows, nutrition_error = _fetch_table_data(
                            cursor,
                            table_candidate,
                            db_settings.get("LIMIT", 100),
                            where_clause=where_clause,
                            where_params=where_params,
                        )
                        if not (
                            nutrition_error and "was not found in PostgreSQL" in nutrition_error
                        ):
                            break
                if show_child_improvement_summary:
                    improvement_table_name = db_settings.get("IMPROVEMENT_TABLE", "improvement_view")
                    improvement_table_candidates = []

                    profile = getattr(request.user, "profile", None)
                    aww_code = ""
                    improvement_where_clause = where_clause
                    improvement_where_params = where_params
                    selected_improvement_awc = ""
                    improvement_scope_awc_codes = []

                    if governance_level == "aww":
                        if profile:
                            selected_improvement_awc = _normalize_awc_code(profile.anganwadi_centre)
                    else:
                        selected_improvement_awc = _normalize_awc_code(selected_anganwadi)
                        if not selected_improvement_awc:
                            scope_anganwadis, scope_anganwadi_error = _fetch_mandal_anganwadi_summary(
                                cursor,
                                primary_table,
                                where_clause=table_where_clause,
                                where_params=table_where_params,
                            )
                            if scope_anganwadi_error:
                                improvement_error = scope_anganwadi_error
                            else:
                                improvement_scope_awc_codes = [
                                    row["code"] for row in scope_anganwadis if row.get("code")
                                ]
                        else:
                            # For non-AWW roles, resolve the exact filter column per candidate table.
                            improvement_where_clause = ""
                            improvement_where_params = []

                    if selected_improvement_awc.startswith("AWS_"):
                        aww_code = "AWW_" + selected_improvement_awc[4:]
                    else:
                        aww_code = selected_improvement_awc

                    if not improvement_error:
                        # Prefer mapped per-AWW table from registry when available.
                        cursor.execute(
                            """
                            SELECT EXISTS (
                                SELECT 1
                                FROM information_schema.tables
                                WHERE table_schema = 'public'
                                  AND table_name = 'improvement_view_registry'
                            )
                            """
                        )
                        has_improvement_registry = cursor.fetchone()[0]
                        if has_improvement_registry and aww_code:
                            cursor.execute(
                                """
                                SELECT table_name
                                FROM public.improvement_view_registry
                                WHERE REPLACE(UPPER(TRIM(awc_code)), 'AWS_', 'AWW_') = %s
                                ORDER BY updated_at DESC NULLS LAST, created_at DESC NULLS LAST
                                LIMIT 1
                                """,
                                [aww_code],
                            )
                            mapped_row = cursor.fetchone()
                            if mapped_row and mapped_row[0]:
                                mapped_table = mapped_row[0].strip()
                                if mapped_table:
                                    improvement_table_candidates.extend(
                                        [mapped_table, f"{mapped_table}_formatted"]
                                    )

                        # Fallback to deterministic table naming by AWW code.
                        if aww_code:
                            code_suffix = re.sub(r"[^a-z0-9_]+", "_", aww_code.lower()).strip("_")
                            if code_suffix:
                                improvement_table_candidates.extend(
                                    [
                                        f"improvement_view_{code_suffix}",
                                        f"improvement_view_{code_suffix}_formatted",
                                    ]
                                )

                        improvement_table_candidates.extend(
                            [
                                improvement_table_name,
                                "improvement_view",
                                "improvemnent_view",
                                "improvement_table",
                            ]
                        )
                        attempted_tables = set()
                        for table_candidate in improvement_table_candidates:
                            table_key = (table_candidate or "").strip().lower()
                            if not table_key or table_key in attempted_tables:
                                continue
                            attempted_tables.add(table_key)
                            candidate_where_clause = improvement_where_clause
                            candidate_where_params = improvement_where_params

                            if governance_level != "aww":
                                candidate_columns = _get_table_columns(cursor, table_candidate)
                                if candidate_columns:
                                    candidate_awc_column = (
                                        "awc_code"
                                        if "awc_code" in candidate_columns
                                        else ("awc_id" if "awc_id" in candidate_columns else "")
                                    )
                                    if selected_improvement_awc:
                                        awc_filter_clause = "REPLACE(UPPER(TRIM({})), 'AWW_', 'AWS_') = %s"
                                        awc_filter_params = [selected_improvement_awc]
                                    elif improvement_scope_awc_codes:
                                        awc_filter_clause = "REPLACE(UPPER(TRIM({})), 'AWW_', 'AWS_') = ANY(%s)"
                                        awc_filter_params = [improvement_scope_awc_codes]
                                    else:
                                        continue
                                    if candidate_awc_column:
                                        candidate_where_clause = (
                                            awc_filter_clause.format(candidate_awc_column)
                                        )
                                        candidate_where_params = awc_filter_params
                                    elif "child_id" in candidate_columns:
                                        join_awc_column = awc_column or "awc_code"
                                        candidate_where_clause = awc_filter_clause.format(join_awc_column)
                                        candidate_where_params = awc_filter_params
                                    else:
                                        # Skip tables that cannot be scoped to a selected AWW.
                                        continue
                            try:
                                improvement_columns, improvement_rows, improvement_error = _fetch_table_data(
                                    cursor,
                                    table_candidate,
                                    db_settings.get("LIMIT", 100),
                                    where_clause=candidate_where_clause,
                                    where_params=candidate_where_params,
                                )
                            except Exception as candidate_exc:
                                improvement_error = f'Failed to read table "{table_candidate}": {candidate_exc}'
                                continue
                            if not (
                                improvement_error and "was not found in PostgreSQL" in improvement_error
                            ):
                                improvement_columns, improvement_rows = _shape_improvement_rows(
                                    improvement_columns,
                                    improvement_rows,
                                )
                                break
    except Exception as exc:
        db_error = f"PostgreSQL read failed: {exc}"
        profile_error = db_error
        minimal_error = db_error
        if show_child_delay_summary:
            delay_error = db_error
        if show_child_neuro_summary:
            neuro_error = db_error
        if show_child_nutrition_summary:
            nutrition_error = db_error
        if show_child_improvement_summary:
            improvement_error = db_error
        if show_sector_anganwadi_selector:
            sector_anganwadi_error = db_error
        if show_mandal_anganwadi_selector:
            mandal_anganwadi_error = db_error
        if show_district_mandal_selector:
            district_mandal_error = db_error
        if show_district_anganwadi_selector:
            district_anganwadi_error = db_error
        if show_state_district_selector:
            state_district_error = db_error
        if show_state_mandal_selector:
            state_mandal_error = db_error
        if show_state_anganwadi_selector:
            state_anganwadi_error = db_error
    if show_child_profile_table or not use_minimal_table_for_registered:
        registered_columns = profile_columns
        registered_rows = profile_rows
        registered_error = profile_error
    else:
        registered_columns = minimal_columns
        registered_rows = minimal_rows
        registered_error = minimal_error

    context = {
        "full_name": request.user.first_name or request.user.username,
        "user_email": request.user.email,
        "governance_level": governance_level,
        "location_context": get_user_location_context(request.user),
        "stats": {
            "registered_children": registered_children_count,
        },
        "activities": [
            ("09:45", "Child ID #E-3021 marked for reassessment."),
            ("10:20", "Batch upload completed by Data Coordinator."),
            ("11:05", "Program report exported for weekly review."),
        ],
        "show_child_profile_table": show_child_profile_table,
        "registered_columns": registered_columns,
        "registered_rows": registered_rows,
        "registered_error": registered_error,
        "profile_columns": profile_columns,
        "profile_rows": profile_rows,
        "profile_error": profile_error,
        "minimal_columns": minimal_columns,
        "minimal_rows": minimal_rows,
        "minimal_error": minimal_error,
        "show_child_delay_summary": show_child_delay_summary,
        "delay_columns": delay_columns,
        "delay_rows": delay_rows,
        "delay_error": delay_error,
        "show_child_neuro_summary": show_child_neuro_summary,
        "neuro_columns": neuro_columns,
        "neuro_rows": neuro_rows,
        "neuro_error": neuro_error,
        "show_child_nutrition_summary": show_child_nutrition_summary,
        "nutrition_columns": nutrition_columns,
        "nutrition_rows": nutrition_rows,
        "nutrition_error": nutrition_error,
        "show_child_improvement_summary": show_child_improvement_summary,
        "improvement_columns": improvement_columns,
        "improvement_rows": improvement_rows,
        "improvement_error": improvement_error,
        "show_sector_anganwadi_selector": show_sector_anganwadi_selector,
        "sector_anganwadis": sector_anganwadis,
        "sector_anganwadi_count": sector_anganwadi_count,
        "sector_anganwadi_error": sector_anganwadi_error,
        "show_mandal_anganwadi_selector": show_mandal_anganwadi_selector,
        "mandal_anganwadis": mandal_anganwadis,
        "mandal_anganwadi_count": mandal_anganwadi_count,
        "mandal_anganwadi_error": mandal_anganwadi_error,
        "show_district_mandal_selector": show_district_mandal_selector,
        "district_mandals": district_mandals,
        "district_mandal_count": district_mandal_count,
        "district_mandal_error": district_mandal_error,
        "selected_district_mandal": selected_district_mandal,
        "selected_district_mandal_display": selected_district_mandal_display,
        "show_district_anganwadi_selector": show_district_anganwadi_selector,
        "district_anganwadis": district_anganwadis,
        "district_anganwadi_count": district_anganwadi_count,
        "district_anganwadi_error": district_anganwadi_error,
        "show_state_district_selector": show_state_district_selector,
        "state_districts": state_districts,
        "state_district_count": state_district_count,
        "state_district_error": state_district_error,
        "selected_state_district": selected_state_district,
        "selected_state_district_display": selected_state_district_display,
        "show_state_mandal_selector": show_state_mandal_selector,
        "state_mandals": state_mandals,
        "state_mandal_count": state_mandal_count,
        "state_mandal_error": state_mandal_error,
        "selected_state_mandal": selected_state_mandal,
        "selected_state_mandal_display": selected_state_mandal_display,
        "show_state_anganwadi_selector": show_state_anganwadi_selector,
        "state_anganwadis": state_anganwadis,
        "state_anganwadi_count": state_anganwadi_count,
        "state_anganwadi_error": state_anganwadi_error,
        "selected_anganwadi": selected_anganwadi,
        "selected_anganwadi_display": selected_anganwadi_display,
        "active_filters_query": request.GET.urlencode(),
    }
    return context


@login_required
def dashboard_view(request):
    context = _build_dashboard_context(request)
    return render(request, "core/dashboard.html", context)


def _coerce_float(value):
    """Safely parse numeric and percentage-like values to float."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text_value = str(value).strip()
    if not text_value:
        return None
    if text_value.endswith("%"):
        text_value = text_value[:-1].strip()
    text_value = text_value.replace(",", "")
    try:
        return float(text_value)
    except ValueError:
        return None


def _build_improvement_analytics(columns, rows):
    """
    Build chart-ready analytics from normalized improvement rows.
    Expected shape: child_id, AWW_CODE, improvement_status, completion(%)
    """
    bucket_labels = ["0-24%", "25-49%", "50-74%", "75-89%", "90-100%"]
    analytics = {
        "total_records": len(rows or []),
        "avg_completion": None,
        "min_completion": None,
        "max_completion": None,
        "high_completion_count": 0,
        "status_chart": {"labels": [], "values": []},
        "completion_bucket_chart": {"labels": bucket_labels, "values": [0, 0, 0, 0, 0]},
        "top_aww_chart": {"labels": [], "values": []},
        "child_completion_chart": {"labels": [], "values": []},
    }
    if not columns or not rows:
        return analytics

    normalized_columns = [str(col).strip().lower().replace("_", " ") for col in columns]
    index_by_name = {name: idx for idx, name in enumerate(normalized_columns)}

    child_idx = index_by_name.get("child id")
    status_idx = index_by_name.get("improvement status")
    completion_idx = index_by_name.get("completion")
    aww_idx = index_by_name.get("aww code")
    if aww_idx is None:
        aww_idx = index_by_name.get("awc code")

    status_counts = {}
    bucket_counts = {label: 0 for label in bucket_labels}
    aww_completion_map = {}
    child_completion_points = []
    completion_values = []

    for row in rows:
        row_values = list(row)

        status_value = "Unknown"
        if status_idx is not None:
            raw_status = row_values[status_idx]
            if raw_status is not None:
                text_status = str(raw_status).strip()
                if text_status:
                    status_value = text_status
        status_counts[status_value] = status_counts.get(status_value, 0) + 1

        completion_value = None
        if completion_idx is not None:
            completion_value = _coerce_float(row_values[completion_idx])
        if completion_value is None:
            continue

        completion_values.append(completion_value)
        if completion_value >= 90:
            analytics["high_completion_count"] += 1

        if completion_value < 25:
            bucket_counts["0-24%"] += 1
        elif completion_value < 50:
            bucket_counts["25-49%"] += 1
        elif completion_value < 75:
            bucket_counts["50-74%"] += 1
        elif completion_value < 90:
            bucket_counts["75-89%"] += 1
        else:
            bucket_counts["90-100%"] += 1

        if aww_idx is not None:
            raw_aww = row_values[aww_idx]
            if raw_aww is not None and str(raw_aww).strip():
                aww_code = _display_awc_code(str(raw_aww))
                aww_completion_map.setdefault(aww_code, []).append(completion_value)

        if child_idx is not None:
            raw_child_id = row_values[child_idx]
            if raw_child_id is not None and str(raw_child_id).strip():
                child_completion_points.append((str(raw_child_id).strip(), round(completion_value, 2)))

    if completion_values:
        analytics["avg_completion"] = round(sum(completion_values) / len(completion_values), 2)
        analytics["min_completion"] = round(min(completion_values), 2)
        analytics["max_completion"] = round(max(completion_values), 2)

    sorted_status_counts = sorted(status_counts.items(), key=lambda item: (-item[1], item[0]))
    analytics["status_chart"] = {
        "labels": [item[0] for item in sorted_status_counts],
        "values": [item[1] for item in sorted_status_counts],
    }
    analytics["completion_bucket_chart"] = {
        "labels": bucket_labels,
        "values": [bucket_counts[label] for label in bucket_labels],
    }

    ranked_aww = []
    for aww_code, completions in aww_completion_map.items():
        if not completions:
            continue
        average_completion = sum(completions) / len(completions)
        ranked_aww.append((aww_code, round(average_completion, 2)))
    ranked_aww.sort(key=lambda item: (-item[1], item[0]))
    top_aww = ranked_aww[:10]
    analytics["top_aww_chart"] = {
        "labels": [item[0] for item in top_aww],
        "values": [item[1] for item in top_aww],
    }

    top_children = sorted(child_completion_points, key=lambda item: (-item[1], item[0]))[:25]
    top_children.reverse()
    analytics["child_completion_chart"] = {
        "labels": [item[0] for item in top_children],
        "values": [item[1] for item in top_children],
    }
    return analytics


@login_required
def analytics_view(request):
    context = _build_dashboard_context(request)
    context["improvement_analytics"] = _build_improvement_analytics(
        context.get("improvement_columns", []),
        context.get("improvement_rows", []),
    )
    return render(request, "core/analytics.html", context)


def _split_schema_table(table_name):
    if "." in table_name:
        schema, table = table_name.split(".", 1)
        return schema, table
    return "public", table_name


def _get_table_columns(cursor, table_name):
    """Return all column names for a table as a set."""
    table_schema, table_only = _split_schema_table(table_name)
    cursor.execute(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = %s AND table_name = %s
        """,
        [table_schema, table_only],
    )
    return {row[0] for row in cursor.fetchall()}


def _fetch_mandal_anganwadi_summary(cursor, table_name, where_clause="", where_params=None):
    """Return distinct Anganwadi centres for a mandal and child counts for each centre."""
    table_schema, table_only = _split_schema_table(table_name)
    columns = _get_table_columns(cursor, table_name)
    awc_column = "awc_code" if "awc_code" in columns else ("awc_id" if "awc_id" in columns else "")
    if not awc_column:
        return [], f'Column "awc_code" was not found in table "{table_name}".'

    count_expr = sql.SQL("COUNT(*)")
    if "child_id" in columns:
        child_expr = sql.SQL("LOWER(TRIM({col}))").format(col=sql.Identifier("child_id"))
        count_expr = sql.SQL("COUNT(DISTINCT {child_expr})").format(child_expr=child_expr)
    awc_expr = sql.SQL("REPLACE(UPPER(TRIM({col})), 'AWW_', 'AWS_')").format(col=sql.Identifier(awc_column))
    summary_where_parts = [
        sql.SQL("{col} IS NOT NULL").format(col=sql.Identifier(awc_column)),
        sql.SQL("TRIM({col}) <> ''").format(col=sql.Identifier(awc_column)),
    ]
    params = list(where_params or [])
    if where_clause:
        summary_where_parts.insert(0, sql.SQL("({})").format(sql.SQL(where_clause)))
    summary_where_clause = sql.SQL(" AND ").join(summary_where_parts)

    query = sql.SQL(
        """
        SELECT
            {awc_expr} AS awc_code_normalized,
            {count_expr} AS child_count
        FROM {schema}.{table}
        WHERE {where_clause}
        GROUP BY {awc_expr}
        ORDER BY {awc_expr}
        """
    ).format(
        awc_expr=awc_expr,
        count_expr=count_expr,
        schema=sql.Identifier(table_schema),
        table=sql.Identifier(table_only),
        where_clause=summary_where_clause,
    )
    cursor.execute(query, params)

    centres = []
    for awc_code, child_count in cursor.fetchall():
        normalized_code = _normalize_awc_code(awc_code)
        if not normalized_code:
            continue
        centres.append(
            {
                "code": normalized_code,
                "display_code": _display_awc_code(normalized_code),
                "child_count": child_count or 0,
            }
        )
    return centres, None


def _fetch_state_district_summary(cursor, table_name, where_clause="", where_params=None):
    """Return distinct districts for state-level selector and child counts for each district."""
    table_schema, table_only = _split_schema_table(table_name)
    columns = _get_table_columns(cursor, table_name)
    district_column = "district_id" if "district_id" in columns else ("district" if "district" in columns else "")
    if not district_column:
        return [], f'Column "district" was not found in table "{table_name}".'

    awc_column = "awc_code" if "awc_code" in columns else ("awc_id" if "awc_id" in columns else "")
    mandal_column = "mandal_id" if "mandal_id" in columns else ("mandal" if "mandal" in columns else "")
    district_expr = sql.SQL("TRIM({col})").format(col=sql.Identifier(district_column))
    child_count_expr = sql.SQL("COUNT(*)")
    if "child_id" in columns:
        child_expr = sql.SQL("LOWER(TRIM({col}))").format(col=sql.Identifier("child_id"))
        if awc_column:
            awc_expr = sql.SQL("REPLACE(UPPER(TRIM({col})), 'AWW_', 'AWS_')").format(col=sql.Identifier(awc_column))
            child_key_expr = sql.SQL("({awc_expr} || '|' || {child_expr})").format(
                awc_expr=awc_expr,
                child_expr=child_expr,
            )
            child_count_expr = sql.SQL("COUNT(DISTINCT {child_key_expr})").format(child_key_expr=child_key_expr)
        else:
            child_count_expr = sql.SQL("COUNT(DISTINCT {child_expr})").format(child_expr=child_expr)
    mandal_count_expr = sql.SQL("0")
    if mandal_column:
        mandal_expr = sql.SQL("LOWER(TRIM({col}))").format(col=sql.Identifier(mandal_column))
        mandal_count_expr = sql.SQL("COUNT(DISTINCT {mandal_expr})").format(mandal_expr=mandal_expr)

    summary_where_parts = [
        sql.SQL("{col} IS NOT NULL").format(col=sql.Identifier(district_column)),
        sql.SQL("TRIM({col}) <> ''").format(col=sql.Identifier(district_column)),
    ]
    params = list(where_params or [])
    if where_clause:
        summary_where_parts.insert(0, sql.SQL("({})").format(sql.SQL(where_clause)))
    summary_where_clause = sql.SQL(" AND ").join(summary_where_parts)

    query = sql.SQL(
        """
        SELECT
            {district_expr} AS district_value,
            {child_count_expr} AS child_count,
            {mandal_count_expr} AS mandal_count
        FROM {schema}.{table}
        WHERE {where_clause}
        GROUP BY {district_expr}
        ORDER BY {district_expr}
        """
    ).format(
        district_expr=district_expr,
        child_count_expr=child_count_expr,
        mandal_count_expr=mandal_count_expr,
        schema=sql.Identifier(table_schema),
        table=sql.Identifier(table_only),
        where_clause=summary_where_clause,
    )
    cursor.execute(query, params)

    district_map = {}
    for district_value, child_count, mandal_count in cursor.fetchall():
        normalized_name = _normalize_district_name(district_value)
        if not normalized_name:
            continue
        code = _district_key(normalized_name)
        if code not in district_map:
            district_map[code] = {
                "code": code,
                "display_name": normalized_name,
                "filter_value": (district_value or "").strip(),
                "child_count": 0,
                "mandal_count": 0,
            }
        district_map[code]["child_count"] += child_count or 0
        district_map[code]["mandal_count"] += mandal_count or 0

    districts = sorted(district_map.values(), key=lambda row: row["display_name"].lower())
    return districts, None


def _fetch_scope_children_count(cursor, table_name, where_clause="", where_params=None):
    """Count unique children in a scope, using awc+child_id when possible."""
    table_schema, table_only = _split_schema_table(table_name)
    columns = _get_table_columns(cursor, table_name)

    if "child_id" in columns:
        child_expr = sql.SQL("LOWER(TRIM({col}))").format(col=sql.Identifier("child_id"))
        awc_column = "awc_code" if "awc_code" in columns else ("awc_id" if "awc_id" in columns else "")
        if awc_column:
            awc_expr = sql.SQL("REPLACE(UPPER(TRIM({col})), 'AWW_', 'AWS_')").format(col=sql.Identifier(awc_column))
            count_expr = sql.SQL("COUNT(DISTINCT ({awc_expr} || '|' || {child_expr}))").format(
                awc_expr=awc_expr,
                child_expr=child_expr,
            )
        else:
            count_expr = sql.SQL("COUNT(DISTINCT {child_expr})").format(child_expr=child_expr)
    else:
        count_expr = sql.SQL("COUNT(*)")

    if where_clause:
        query = sql.SQL("SELECT {count_expr} FROM {schema}.{table} WHERE {where_clause}").format(
            count_expr=count_expr,
            schema=sql.Identifier(table_schema),
            table=sql.Identifier(table_only),
            where_clause=sql.SQL(where_clause),
        )
        cursor.execute(query, where_params or [])
    else:
        query = sql.SQL("SELECT {count_expr} FROM {schema}.{table}").format(
            count_expr=count_expr,
            schema=sql.Identifier(table_schema),
            table=sql.Identifier(table_only),
        )
        cursor.execute(query)
    return cursor.fetchone()[0]


def _fetch_district_mandal_summary(cursor, table_name, where_clause="", where_params=None):
    """Return distinct mandals for a district and counts for each mandal."""
    table_schema, table_only = _split_schema_table(table_name)
    columns = _get_table_columns(cursor, table_name)
    mandal_column = "mandal_id" if "mandal_id" in columns else ("mandal" if "mandal" in columns else "")
    if not mandal_column:
        return [], f'Column "mandal" was not found in table "{table_name}".'

    awc_column = "awc_code" if "awc_code" in columns else ("awc_id" if "awc_id" in columns else "")
    mandal_expr = sql.SQL("TRIM({col})").format(col=sql.Identifier(mandal_column))
    child_count_expr = sql.SQL("COUNT(*)")
    if "child_id" in columns:
        child_expr = sql.SQL("LOWER(TRIM({col}))").format(col=sql.Identifier("child_id"))
        if awc_column:
            awc_expr_for_child = sql.SQL("REPLACE(UPPER(TRIM({col})), 'AWW_', 'AWS_')").format(col=sql.Identifier(awc_column))
            child_key_expr = sql.SQL("({awc_expr} || '|' || {child_expr})").format(
                awc_expr=awc_expr_for_child,
                child_expr=child_expr,
            )
            child_count_expr = sql.SQL("COUNT(DISTINCT {child_key_expr})").format(child_key_expr=child_key_expr)
        else:
            child_count_expr = sql.SQL("COUNT(DISTINCT {child_expr})").format(child_expr=child_expr)
    awc_count_expr = sql.SQL("0")
    if awc_column:
        awc_expr = sql.SQL("REPLACE(UPPER(TRIM({col})), 'AWW_', 'AWS_')").format(col=sql.Identifier(awc_column))
        awc_count_expr = sql.SQL("COUNT(DISTINCT {awc_expr})").format(awc_expr=awc_expr)

    summary_where_parts = [
        sql.SQL("{col} IS NOT NULL").format(col=sql.Identifier(mandal_column)),
        sql.SQL("TRIM({col}) <> ''").format(col=sql.Identifier(mandal_column)),
    ]
    params = list(where_params or [])
    if where_clause:
        summary_where_parts.insert(0, sql.SQL("({})").format(sql.SQL(where_clause)))
    summary_where_clause = sql.SQL(" AND ").join(summary_where_parts)

    query = sql.SQL(
        """
        SELECT
            {mandal_expr} AS mandal_value,
            {child_count_expr} AS child_count,
            {awc_count_expr} AS anganwadi_count
        FROM {schema}.{table}
        WHERE {where_clause}
        GROUP BY {mandal_expr}
        ORDER BY {mandal_expr}
        """
    ).format(
        mandal_expr=mandal_expr,
        child_count_expr=child_count_expr,
        awc_count_expr=awc_count_expr,
        schema=sql.Identifier(table_schema),
        table=sql.Identifier(table_only),
        where_clause=summary_where_clause,
    )
    cursor.execute(query, params)

    mandal_map = {}
    for mandal_value, child_count, anganwadi_count in cursor.fetchall():
        normalized_name = _normalize_mandal_name(mandal_value)
        if not normalized_name:
            continue
        code = _mandal_key(normalized_name)
        if code not in mandal_map:
            mandal_map[code] = {
                "code": code,
                "display_name": normalized_name,
                "filter_value": (mandal_value or "").strip(),
                "child_count": 0,
                "anganwadi_count": 0,
            }
        mandal_map[code]["child_count"] += child_count or 0
        mandal_map[code]["anganwadi_count"] += anganwadi_count or 0

    mandals = sorted(mandal_map.values(), key=lambda row: row["display_name"].lower())
    return mandals, None


def _fetch_table_data(cursor, table_name, limit, order_by=None, exclude_columns=None, where_clause="", where_params=None):
    table_schema, table_only = _split_schema_table(table_name)
    cursor.execute(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = %s AND table_name = %s
        ORDER BY ordinal_position
        """,
        [table_schema, table_only],
    )
    columns = [row[0] for row in cursor.fetchall()]

    if not columns:
        return [], [], f'Table "{table_name}" was not found in PostgreSQL.'
    
    # Filter out excluded columns
    if exclude_columns is None:
        exclude_columns = []
    columns_to_keep = [col for col in columns if col not in exclude_columns]
    exclude_indices = [i for i, col in enumerate(columns) if col in exclude_columns]
    
    # Check if table has district_id column for filtering
    has_district_id = "district_id" in columns
    is_child_profile_table = table_only.lower() == "child_profile"
    is_developmental_risk_table = table_only.lower() == "developmental_risk_score"
    is_neuro_logical_risk_table = table_only.lower() == "neuro_logical_risk"
    is_nutrition_table = table_only.lower() in {"nutrition_result", "nutrtion_score", "nutrition"}
    is_improvement_table = table_only.lower().startswith("improvement_view") or table_only.lower() == "improvement_table"
    has_awc_location_column = "awc_code" in columns or "awc_id" in columns
    is_screening_scoped_table = is_developmental_risk_table or is_neuro_logical_risk_table
    has_screening_id = "screening_id" in columns
    joined_improvement_awc_alias = None
    joined_improvement_awc_expr = None
    if is_improvement_table and not has_awc_location_column:
        child_profile_columns = _get_table_columns(cursor, f"{table_schema}.child_profile")
        child_profile_awc_column = (
            "awc_code"
            if "awc_code" in child_profile_columns
            else ("awc_id" if "awc_id" in child_profile_columns else "")
        )
        if child_profile_awc_column:
            joined_improvement_awc_alias = "awc_code"
            joined_improvement_awc_expr = sql.SQL(
                "REPLACE(UPPER(TRIM(child_profile.{col})), 'AWW_', 'AWS_')"
            ).format(col=sql.Identifier(child_profile_awc_column))
    
    # Build query with optional WHERE clause
    if where_clause and not has_district_id:
        # AWW-scoped tables with awc columns can be filtered directly without child_profile joins.
        if (is_nutrition_table or is_improvement_table) and has_awc_location_column:
            if order_by and order_by in columns:
                query = sql.SQL("SELECT * FROM {}.{} WHERE {} ORDER BY {} LIMIT %s").format(
                    sql.Identifier(table_schema),
                    sql.Identifier(table_only),
                    sql.SQL(where_clause),
                    sql.Identifier(order_by),
                )
            else:
                query = sql.SQL("SELECT * FROM {}.{} WHERE {} LIMIT %s").format(
                    sql.Identifier(table_schema),
                    sql.Identifier(table_only),
                    sql.SQL(where_clause),
                )
            params = (where_params or []) + [limit]
        # Screening-level risk rows are keyed by screening_id; child_id is not unique across AWWs.
        # Scope these rows via screening_event to prevent cross-AWW data leakage.
        elif is_screening_scoped_table and has_screening_id:
            qualified_where_clause = _qualify_location_filter_columns(where_clause, "screening_event")
            if order_by and order_by in columns:
                query = sql.SQL(
                    "SELECT {table}.* FROM {schema}.{table} "
                    "JOIN {schema}.screening_event ON {table}.screening_id = screening_event.id "
                    "WHERE {where_clause} ORDER BY {table}.{order_by} LIMIT %s"
                ).format(
                    schema=sql.Identifier(table_schema),
                    table=sql.Identifier(table_only),
                    where_clause=sql.SQL(qualified_where_clause),
                    order_by=sql.Identifier(order_by),
                )
            else:
                query = sql.SQL(
                    "SELECT {table}.* FROM {schema}.{table} "
                    "JOIN {schema}.screening_event ON {table}.screening_id = screening_event.id "
                    "WHERE {where_clause} LIMIT %s"
                ).format(
                    schema=sql.Identifier(table_schema),
                    table=sql.Identifier(table_only),
                    where_clause=sql.SQL(qualified_where_clause),
                )
            params = (where_params or []) + [limit]
        # For tables without district_id, join with child_profile
        # Check if table has child_id column
        elif "child_id" in columns and not is_child_profile_table:
            qualified_where_clause = _qualify_location_filter_columns(where_clause, "child_profile")
            if order_by and order_by in columns:
                if is_improvement_table and joined_improvement_awc_expr is not None:
                    query = sql.SQL(
                        "SELECT DISTINCT {table}.*, {joined_awc_expr} AS {joined_awc_alias} "
                        "FROM {schema}.{table} "
                        "JOIN {schema}.child_profile ON {table}.child_id = child_profile.child_id "
                        "WHERE {where_clause} ORDER BY {order_by} LIMIT %s"
                    ).format(
                        schema=sql.Identifier(table_schema),
                        table=sql.Identifier(table_only),
                        joined_awc_expr=joined_improvement_awc_expr,
                        joined_awc_alias=sql.Identifier(joined_improvement_awc_alias),
                        where_clause=sql.SQL(qualified_where_clause),
                        order_by=sql.Identifier(f"{table_only}.{order_by}" if "." not in order_by else order_by),
                    )
                else:
                    select_prefix = "SELECT DISTINCT {table}.*" if is_improvement_table else "SELECT {table}.*"
                    query = sql.SQL(
                        f"{select_prefix} FROM {{schema}}.{{table}} "
                        "JOIN {schema}.child_profile ON {table}.child_id = child_profile.child_id "
                        "WHERE {where_clause} ORDER BY {order_by} LIMIT %s"
                    ).format(
                        schema=sql.Identifier(table_schema),
                        table=sql.Identifier(table_only),
                        where_clause=sql.SQL(qualified_where_clause),
                        order_by=sql.Identifier(f"{table_only}.{order_by}" if "." not in order_by else order_by),
                    )
            else:
                if is_improvement_table and joined_improvement_awc_expr is not None:
                    query = sql.SQL(
                        "SELECT DISTINCT {table}.*, {joined_awc_expr} AS {joined_awc_alias} "
                        "FROM {schema}.{table} "
                        "JOIN {schema}.child_profile ON {table}.child_id = child_profile.child_id "
                        "WHERE {where_clause} LIMIT %s"
                    ).format(
                        schema=sql.Identifier(table_schema),
                        table=sql.Identifier(table_only),
                        joined_awc_expr=joined_improvement_awc_expr,
                        joined_awc_alias=sql.Identifier(joined_improvement_awc_alias),
                        where_clause=sql.SQL(qualified_where_clause),
                    )
                else:
                    select_prefix = "SELECT DISTINCT {table}.*" if is_improvement_table else "SELECT {table}.*"
                    query = sql.SQL(
                        f"{select_prefix} FROM {{schema}}.{{table}} "
                        "JOIN {schema}.child_profile ON {table}.child_id = child_profile.child_id "
                        "WHERE {where_clause} LIMIT %s"
                    ).format(
                        schema=sql.Identifier(table_schema),
                        table=sql.Identifier(table_only),
                        where_clause=sql.SQL(qualified_where_clause),
                    )
            params = (where_params or []) + [limit]
        else:
            # For child_profile itself (or tables without child_id), apply filter directly.
            if order_by and order_by in columns:
                query = sql.SQL("SELECT * FROM {}.{} WHERE {} ORDER BY {} LIMIT %s").format(
                    sql.Identifier(table_schema),
                    sql.Identifier(table_only),
                    sql.SQL(where_clause),
                    sql.Identifier(order_by),
                )
            else:
                query = sql.SQL("SELECT * FROM {}.{} WHERE {} LIMIT %s").format(
                    sql.Identifier(table_schema),
                    sql.Identifier(table_only),
                    sql.SQL(where_clause),
                )
            params = (where_params or []) + [limit]
    elif where_clause and has_district_id:
        # Table has district_id, apply filter directly
        if order_by and order_by in columns:
            query = sql.SQL("SELECT * FROM {}.{} WHERE {} ORDER BY {} LIMIT %s").format(
                sql.Identifier(table_schema),
                sql.Identifier(table_only),
                sql.SQL(where_clause),
                sql.Identifier(order_by),
            )
        else:
            query = sql.SQL("SELECT * FROM {}.{} WHERE {} LIMIT %s").format(
                sql.Identifier(table_schema),
                sql.Identifier(table_only),
                sql.SQL(where_clause),
            )
        params = (where_params or []) + [limit]
    else:
        if order_by and order_by in columns:
            query = sql.SQL("SELECT * FROM {}.{} ORDER BY {} LIMIT %s").format(
                sql.Identifier(table_schema),
                sql.Identifier(table_only),
                sql.Identifier(order_by),
            )
        else:
            query = sql.SQL("SELECT * FROM {}.{} LIMIT %s").format(
                sql.Identifier(table_schema),
                sql.Identifier(table_only),
            )
        params = [limit]
    
    cursor.execute(query, params)
    rows = cursor.fetchall()
    # Remove excluded columns from rows
    if exclude_indices:
        filtered_rows = []
        for row in rows:
            row_list = list(row)
            filtered_row = tuple(val for i, val in enumerate(row_list) if i not in exclude_indices)
            filtered_rows.append(filtered_row)
        rows = filtered_rows
    if (
        joined_improvement_awc_alias
        and joined_improvement_awc_alias not in columns_to_keep
        and joined_improvement_awc_alias not in exclude_columns
    ):
        columns_to_keep.append(joined_improvement_awc_alias)
    formatted_columns = _format_column_names(columns_to_keep)
    # Format date columns
    formatted_rows = _format_date_columns(formatted_columns, rows)
    return formatted_columns, formatted_rows, None


def _fetch_table_count(cursor, table_name, distinct_column=None, where_clause="", where_params=None):
    table_schema, table_only = _split_schema_table(table_name)
    
    # Check if table has district_id column
    cursor.execute(
        """
        SELECT EXISTS (
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = %s
              AND table_name = %s
              AND column_name = 'district_id'
        )
        """,
        [table_schema, table_only],
    )
    has_district_id = cursor.fetchone()[0]
    is_child_profile_table = table_only.lower() == "child_profile"
    
    if distinct_column:
        cursor.execute(
            """
            SELECT EXISTS (
                SELECT 1
                FROM information_schema.columns
                WHERE table_schema = %s
                  AND table_name = %s
                  AND column_name = %s
            )
            """,
            [table_schema, table_only, distinct_column],
        )
        has_distinct_column = cursor.fetchone()[0]
        
        if has_distinct_column:
            # Has distinct column
            if where_clause and not has_district_id:
                # No district_id, need to join with child_profile
                cursor.execute(
                    """
                    SELECT EXISTS (
                        SELECT 1
                        FROM information_schema.columns
                        WHERE table_schema = %s
                          AND table_name = %s
                          AND column_name = 'child_id'
                    )
                    """,
                    [table_schema, table_only],
                )
                has_child_id = cursor.fetchone()[0]
                
                if has_child_id and not is_child_profile_table:
                    qualified_where_clause = _qualify_location_filter_columns(where_clause, "child_profile")
                    query = sql.SQL("SELECT COUNT(DISTINCT {table}.{distinct}) FROM {schema}.{table} JOIN {schema}.child_profile ON {table}.child_id = child_profile.child_id WHERE {where_clause}").format(
                        schema=sql.Identifier(table_schema),
                        table=sql.Identifier(table_only),
                        distinct=sql.Identifier(distinct_column),
                        where_clause=sql.SQL(qualified_where_clause),
                    )
                    cursor.execute(query, where_params or [])
                elif is_child_profile_table:
                    query = sql.SQL("SELECT COUNT(DISTINCT {}) FROM {}.{} WHERE {}").format(
                        sql.Identifier(distinct_column),
                        sql.Identifier(table_schema),
                        sql.Identifier(table_only),
                        sql.SQL(where_clause),
                    )
                    cursor.execute(query, where_params or [])
                else:
                    # Can't join, just count
                    query = sql.SQL("SELECT COUNT(DISTINCT {}) FROM {}.{}").format(
                        sql.Identifier(distinct_column),
                        sql.Identifier(table_schema),
                        sql.Identifier(table_only),
                    )
                    cursor.execute(query)
            elif where_clause and has_district_id:
                # Has district_id, apply filter directly
                query = sql.SQL("SELECT COUNT(DISTINCT {}) FROM {}.{} WHERE {}").format(
                    sql.Identifier(distinct_column),
                    sql.Identifier(table_schema),
                    sql.Identifier(table_only),
                    sql.SQL(where_clause),
                )
                cursor.execute(query, where_params or [])
            else:
                # No where clause
                query = sql.SQL("SELECT COUNT(DISTINCT {}) FROM {}.{}").format(
                    sql.Identifier(distinct_column),
                    sql.Identifier(table_schema),
                    sql.Identifier(table_only),
                )
                cursor.execute(query)
        else:
            # No distinct column, count all rows
            if where_clause and not has_district_id:
                # No district_id, need to join with child_profile
                cursor.execute(
                    """
                    SELECT EXISTS (
                        SELECT 1
                        FROM information_schema.columns
                        WHERE table_schema = %s
                          AND table_name = %s
                          AND column_name = 'child_id'
                    )
                    """,
                    [table_schema, table_only],
                )
                has_child_id = cursor.fetchone()[0]
                
                if has_child_id and not is_child_profile_table:
                    qualified_where_clause = _qualify_location_filter_columns(where_clause, "child_profile")
                    query = sql.SQL("SELECT COUNT(*) FROM {schema}.{table} JOIN {schema}.child_profile ON {table}.child_id = child_profile.child_id WHERE {where_clause}").format(
                        schema=sql.Identifier(table_schema),
                        table=sql.Identifier(table_only),
                        where_clause=sql.SQL(qualified_where_clause),
                    )
                    cursor.execute(query, where_params or [])
                elif is_child_profile_table:
                    query = sql.SQL("SELECT COUNT(*) FROM {}.{} WHERE {}").format(
                        sql.Identifier(table_schema),
                        sql.Identifier(table_only),
                        sql.SQL(where_clause),
                    )
                    cursor.execute(query, where_params or [])
                else:
                    # Can't join, just count
                    query = sql.SQL("SELECT COUNT(*) FROM {}.{}").format(
                        sql.Identifier(table_schema),
                        sql.Identifier(table_only),
                    )
                    cursor.execute(query)
            elif where_clause and has_district_id:
                # Has district_id, apply filter directly
                query = sql.SQL("SELECT COUNT(*) FROM {}.{} WHERE {}").format(
                    sql.Identifier(table_schema),
                    sql.Identifier(table_only),
                    sql.SQL(where_clause),
                )
                cursor.execute(query, where_params or [])
            else:
                # No where clause
                query = sql.SQL("SELECT COUNT(*) FROM {}.{}").format(
                    sql.Identifier(table_schema),
                    sql.Identifier(table_only),
                )
                cursor.execute(query)
    else:
        # No distinct column specified
        if where_clause and not has_district_id:
            # No district_id, need to join with child_profile
            cursor.execute(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM information_schema.columns
                    WHERE table_schema = %s
                      AND table_name = %s
                      AND column_name = 'child_id'
                )
                """,
                [table_schema, table_only],
            )
            has_child_id = cursor.fetchone()[0]
            
            if has_child_id and not is_child_profile_table:
                qualified_where_clause = _qualify_location_filter_columns(where_clause, "child_profile")
                query = sql.SQL("SELECT COUNT(*) FROM {schema}.{table} JOIN {schema}.child_profile ON {table}.child_id = child_profile.child_id WHERE {where_clause}").format(
                    schema=sql.Identifier(table_schema),
                    table=sql.Identifier(table_only),
                    where_clause=sql.SQL(qualified_where_clause),
                )
                cursor.execute(query, where_params or [])
            elif is_child_profile_table:
                query = sql.SQL("SELECT COUNT(*) FROM {}.{} WHERE {}").format(
                    sql.Identifier(table_schema),
                    sql.Identifier(table_only),
                    sql.SQL(where_clause),
                )
                cursor.execute(query, where_params or [])
            else:
                # Can't join, just count
                query = sql.SQL("SELECT COUNT(*) FROM {}.{}").format(
                    sql.Identifier(table_schema),
                    sql.Identifier(table_only),
                )
                cursor.execute(query)
        elif where_clause and has_district_id:
            # Has district_id, apply filter directly
            query = sql.SQL("SELECT COUNT(*) FROM {}.{} WHERE {}").format(
                sql.Identifier(table_schema),
                sql.Identifier(table_only),
                sql.SQL(where_clause),
            )
            cursor.execute(query, where_params or [])
        else:
            # No where clause
            query = sql.SQL("SELECT COUNT(*) FROM {}.{}").format(
                sql.Identifier(table_schema),
                sql.Identifier(table_only),
            )
            cursor.execute(query)
    
    return cursor.fetchone()[0]
