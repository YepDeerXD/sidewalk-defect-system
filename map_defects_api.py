from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware

from db_sqlserver import get_connection


app = FastAPI(
    title="Sidewalk Map Defects API",
    description=(
        "Read-only API for the desktop map. It exposes SQL Server defect reports "
        "in the same flat format as the current data/defects_sample.json file."
    ),
    version="0.1.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET"],
    allow_headers=["*"],
)


def _format_datetime(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _row_to_dict(row: Any, description: Any) -> dict[str, Any]:
    return {column[0]: getattr(row, column[0]) for column in description}


def _to_json_number(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, Decimal):
        if value == value.to_integral_value():
            return int(value)
        return float(value)
    return value


def _load_columns(cursor, table_name: str) -> set[str]:
    cursor.execute(
        """
        SELECT COLUMN_NAME
        FROM INFORMATION_SCHEMA.COLUMNS
        WHERE TABLE_SCHEMA = 'dbo' AND TABLE_NAME = ?
        """,
        table_name,
    )
    return {str(row.COLUMN_NAME) for row in cursor.fetchall()}


def _display_column_expr(alias: str, columns: set[str]) -> str:
    candidates = [name for name in ("Name", "Title", "DisplayName", "Code") if name in columns]
    if not candidates:
        return "NULL"
    parts = ", ".join(f"{alias}.[{name}]" for name in candidates)
    return f"COALESCE({parts})"


def _normalized_statuses(status: Any) -> list[str]:
    if status is None:
        return []
    if isinstance(status, list):
        return _normalized_values(status)
    status = str(status).strip()
    return [status] if status else []


def _normalized_values(values: Optional[list[str]]) -> list[str]:
    if not values:
        return []
    result = []
    for value in values:
        value = str(value).strip()
        if value:
            result.append(value)
    return result


def _extract_district_from_address(address: Any) -> str:
    parts = [part.strip() for part in str(address or "").split(",")]

    for part in parts:
        if "район" in part.lower():
            return part

    return ""


def _district_variants(districts: list[str]) -> list[str]:
    result = []

    for district in districts:
        district = district.strip()
        if not district:
            continue

        variants = [district]
        if "район" not in district.lower():
            variants.append(f"{district} район")

        for variant in variants:
            if variant not in result:
                result.append(variant)

    return result


def _in_clause(column_sql: str, values: list[str], params: list[Any]) -> str:
    placeholders = ", ".join("?" for _ in values)
    params.extend(values)
    return f"{column_sql} IN ({placeholders})"


def _district_match_clause(districts: list[str], params: list[Any]) -> str:
    district_parts = []

    for district in _district_variants(districts):
        district_parts.append(
            "("
            "dr.Address = ? "
            "OR dr.Address LIKE ? "
            "OR dr.Address LIKE ? "
            "OR dr.Address LIKE ?"
            ")"
        )
        params.extend(
            [
                district,
                f"{district},%",
                f"%, {district},%",
                f"%, {district}",
            ]
        )

    if not district_parts:
        return "1 = 1"

    return "(" + " OR ".join(district_parts) + ")"


def _type_match_clause(defect_types: list[str], defect_type_columns: set[str], params: list[Any]) -> str:
    type_parts = []
    for column_name in ("Code", "Name", "Title", "DisplayName"):
        if column_name in defect_type_columns:
            type_parts.append(_in_clause(f"dt.[{column_name}]", defect_types, params))
    type_parts.extend(
        [
            _in_clause(
                "JSON_VALUE(CASE WHEN ISJSON(da.RawJson) = 1 THEN da.RawJson ELSE NULL END, '$.main_defect_type')",
                defect_types,
                params,
            ),
            _in_clause(
                "JSON_VALUE(CASE WHEN ISJSON(da.RawJson) = 1 THEN da.RawJson ELSE NULL END, '$.dominant_class')",
                defect_types,
                params,
            ),
        ]
    )
    return "(" + " OR ".join(type_parts) + ")"


def _parse_defect_pairs(defect_pairs: Optional[list[str]]) -> list[tuple[str, str]]:
    pairs = []
    for raw_pair in _normalized_values(defect_pairs):
        if "|" not in raw_pair:
            continue
        defect_type, overall_status = raw_pair.split("|", 1)
        defect_type = defect_type.strip()
        overall_status = overall_status.strip()
        if defect_type and overall_status:
            pairs.append((defect_type, overall_status))
    return pairs


def _build_filter_sql(
    status: Any,
    captured_date: Optional[date],
    captured_date_from: Optional[date],
    captured_date_to: Optional[date],
    districts: Optional[list[str]],
    defect_types: Optional[list[str]],
    overall_statuses: Optional[list[str]],
    defect_pairs: Optional[list[str]],
    defect_type_columns: set[str],
) -> tuple[str, list[Any]]:
    status_clause = None
    user_clauses = []
    params: list[Any] = []

    statuses = _normalized_statuses(status)
    districts = _normalized_values(districts)
    defect_types = _normalized_values(defect_types)
    overall_statuses = _normalized_values(overall_statuses)
    parsed_pairs = _parse_defect_pairs(defect_pairs)

    if statuses:
        status_clause = _in_clause("ps.Code", statuses, params)

    if captured_date is not None:
        user_clauses.append("CONVERT(date, dr.CapturedAt) = ?")
        params.append(captured_date.isoformat())

    if captured_date_from is not None:
        user_clauses.append("CONVERT(date, dr.CapturedAt) >= ?")
        params.append(captured_date_from.isoformat())

    if captured_date_to is not None:
        user_clauses.append("CONVERT(date, dr.CapturedAt) <= ?")
        params.append(captured_date_to.isoformat())

    if districts:
        user_clauses.append(_district_match_clause(districts, params))

    if defect_types:
        user_clauses.append(_type_match_clause(defect_types, defect_type_columns, params))

    if overall_statuses:
        user_clauses.append(_in_clause("da.OverallStatus", overall_statuses, params))

    if parsed_pairs:
        pair_clauses = []
        for defect_type, overall_status in parsed_pairs:
            pair_clauses.append(
                "("
                + _type_match_clause([defect_type], defect_type_columns, params)
                + " AND da.OverallStatus = ?)"
            )
            params.append(overall_status)
        user_clauses.append("(" + " OR ".join(pair_clauses) + ")")

    clauses = []
    if status_clause is not None:
        clauses.append(status_clause)
    if user_clauses:
        clauses.append("(" + " AND ".join(user_clauses) + ")")

    if not clauses:
        return "", params
    return "WHERE " + " AND ".join(clauses), params


def _load_recommendations(cursor, analysis_ids: list[int]) -> dict[int, list[str]]:
    if not analysis_ids:
        return {}

    placeholders = ", ".join("?" for _ in analysis_ids)
    cursor.execute(
        f"""
        SELECT AnalysisId, Text
        FROM dbo.AnalysisRecommendation
        WHERE AnalysisId IN ({placeholders})
        ORDER BY AnalysisId, SortOrder, Id
        """,
        analysis_ids,
    )

    result: dict[int, list[str]] = {}
    for row in cursor.fetchall():
        result.setdefault(int(row.AnalysisId), []).append(str(row.Text))
    return result


def _load_defect_counts(cursor, analysis_ids: list[int]) -> dict[int, dict[str, int]]:
    if not analysis_ids:
        return {}

    defect_type_columns = _load_columns(cursor, "DefectType")
    defect_type_expr = _display_column_expr("dt", defect_type_columns)
    placeholders = ", ".join("?" for _ in analysis_ids)

    cursor.execute(
        f"""
        SELECT
            adc.AnalysisId,
            {defect_type_expr} AS DefectType,
            adc.Count
        FROM dbo.AnalysisDefectCount adc
        LEFT JOIN dbo.DefectType dt ON dt.Id = adc.DefectTypeId
        WHERE adc.AnalysisId IN ({placeholders})
        ORDER BY adc.AnalysisId, adc.Id
        """,
        analysis_ids,
    )

    result: dict[int, dict[str, int]] = {}
    for row in cursor.fetchall():
        defect_type = row.DefectType
        if defect_type is None:
            continue
        result.setdefault(int(row.AnalysisId), {})[str(defect_type)] = int(row.Count or 0)
    return result


def _build_map_defect(row: dict[str, Any], recommendations: list[str], defect_counts: dict[str, int]) -> dict[str, Any]:
    raw_json = row.get("RawJson")
    parsed_raw: dict[str, Any] = {}
    if raw_json:
        try:
            parsed_raw = json.loads(raw_json)
        except (TypeError, json.JSONDecodeError):
            parsed_raw = {}

    main_defect_type = (
        row.get("MainDefectType")
        or parsed_raw.get("main_defect_type")
        or parsed_raw.get("dominant_class")
    )
    result_photo_path = row.get("ResultPhotoPath") or parsed_raw.get("result_photo_path") or ""
    recommendation_text = "; ".join(recommendations)
    if not recommendation_text:
        raw_recommendations = parsed_raw.get("recommendations")
        if isinstance(raw_recommendations, list):
            recommendation_text = "; ".join(str(item) for item in raw_recommendations)
        else:
            recommendation_text = str(parsed_raw.get("recommendation") or "")

    return {
        "id": row.get("Id"),
        "request_id": str(row.get("RequestGuid") or ""),
        "address": row.get("Address") or "",
        "district": _extract_district_from_address(row.get("Address")),
        "latitude": float(row["Latitude"]) if row.get("Latitude") is not None else None,
        "longitude": float(row["Longitude"]) if row.get("Longitude") is not None else None,
        "captured_at": _format_datetime(row.get("CapturedAt")),
        "received_at": _format_datetime(row.get("ReceivedAt")),
        "processing_status": row.get("ProcessingStatus"),
        "main_defect_type": main_defect_type,
        "overall_score": _to_json_number(row.get("OverallScore")),
        "overall_status": row.get("OverallStatus"),
        "total_defect_area_percent": _to_json_number(row.get("TotalDefectAreaPercent")),
        "recommendation": recommendation_text,
        "recommendations": recommendations or parsed_raw.get("recommendations") or [],
        "defect_counts": defect_counts or parsed_raw.get("defect_counts") or {},
        "result_photo_path": result_photo_path,
    }


def fetch_map_defects(
    status: Any = "Analyzed",
    captured_date: Optional[date] = None,
    captured_date_from: Optional[date] = None,
    captured_date_to: Optional[date] = None,
    districts: Optional[list[str]] = None,
    defect_types: Optional[list[str]] = None,
    overall_statuses: Optional[list[str]] = None,
    defect_pairs: Optional[list[str]] = None,
    limit: int = 1000,
    offset: int = 0,
) -> list[dict[str, Any]]:
    conn = get_connection()
    cursor = conn.cursor()
    try:
        defect_type_columns = _load_columns(cursor, "DefectType")
        status_columns = _load_columns(cursor, "ProcessingStatus")
        defect_type_expr = _display_column_expr("dt", defect_type_columns)
        status_expr = _display_column_expr("ps", status_columns)
        filter_sql, filter_params = _build_filter_sql(
            status=status,
            captured_date=captured_date,
            captured_date_from=captured_date_from,
            captured_date_to=captured_date_to,
            districts=districts,
            defect_types=defect_types,
            overall_statuses=overall_statuses,
            defect_pairs=defect_pairs,
            defect_type_columns=defect_type_columns,
        )

        cursor.execute(
            f"""
            WITH LatestAnalysis AS (
                SELECT
                    da.*,
                    ROW_NUMBER() OVER (
                        PARTITION BY da.ReportId
                        ORDER BY da.AnalyzedAt DESC, da.Id DESC
                    ) AS rn
                FROM dbo.DefectAnalysis da
            )
            SELECT
                dr.Id,
                dr.RequestGuid,
                dr.Address,
                dr.Latitude,
                dr.Longitude,
                dr.CapturedAt,
                dr.ReceivedAt,
                {status_expr} AS ProcessingStatus,
                da.Id AS AnalysisId,
                da.OverallScore,
                da.OverallStatus,
                da.TotalDefectAreaPercent,
                da.RawJson,
                {defect_type_expr} AS MainDefectType,
                result_photo.FilePath AS ResultPhotoPath
            FROM dbo.DefectReport dr
            LEFT JOIN dbo.ProcessingStatus ps ON ps.Id = dr.ProcessingStatusId
            LEFT JOIN LatestAnalysis da ON da.ReportId = dr.Id AND da.rn = 1
            LEFT JOIN dbo.DefectType dt ON dt.Id = da.MainDefectTypeId
            OUTER APPLY (
                SELECT TOP 1 rp.FilePath
                FROM dbo.ReportPhoto rp
                INNER JOIN dbo.PhotoType pt ON pt.Id = rp.PhotoTypeId
                WHERE rp.ReportId = dr.Id AND pt.Code = 'result'
                ORDER BY rp.CreatedAt DESC, rp.Id DESC
            ) result_photo
            {filter_sql}
            ORDER BY COALESCE(da.AnalyzedAt, dr.ReceivedAt) DESC, dr.Id DESC
            OFFSET ? ROWS FETCH NEXT ? ROWS ONLY
            """,
            (*filter_params, offset, limit),
        )

        description = cursor.description
        rows = [_row_to_dict(row, description) for row in cursor.fetchall()]
        analysis_ids = [int(row["AnalysisId"]) for row in rows if row.get("AnalysisId") is not None]
        recommendations_by_analysis = _load_recommendations(cursor, analysis_ids)
        counts_by_analysis = _load_defect_counts(cursor, analysis_ids)

        defects = []
        for row in rows:
            analysis_id = row.get("AnalysisId")
            recommendations = recommendations_by_analysis.get(int(analysis_id), []) if analysis_id else []
            counts = counts_by_analysis.get(int(analysis_id), {}) if analysis_id else {}
            defect = _build_map_defect(row, recommendations, counts)
            if defect["latitude"] is not None and defect["longitude"] is not None:
                defects.append(defect)
        return defects
    finally:
        conn.close()


def count_map_defects(
    status: Any = "Analyzed",
    captured_date: Optional[date] = None,
    captured_date_from: Optional[date] = None,
    captured_date_to: Optional[date] = None,
    districts: Optional[list[str]] = None,
    defect_types: Optional[list[str]] = None,
    overall_statuses: Optional[list[str]] = None,
    defect_pairs: Optional[list[str]] = None,
) -> int:
    conn = get_connection()
    cursor = conn.cursor()
    try:
        defect_type_columns = _load_columns(cursor, "DefectType")
        filter_sql, filter_params = _build_filter_sql(
            status=status,
            captured_date=captured_date,
            captured_date_from=captured_date_from,
            captured_date_to=captured_date_to,
            districts=districts,
            defect_types=defect_types,
            overall_statuses=overall_statuses,
            defect_pairs=defect_pairs,
            defect_type_columns=defect_type_columns,
        )
        cursor.execute(
            f"""
            WITH LatestAnalysis AS (
                SELECT
                    da.*,
                    ROW_NUMBER() OVER (
                        PARTITION BY da.ReportId
                        ORDER BY da.AnalyzedAt DESC, da.Id DESC
                    ) AS rn
                FROM dbo.DefectAnalysis da
            )
            SELECT COUNT_BIG(*) AS Total
            FROM dbo.DefectReport dr
            LEFT JOIN dbo.ProcessingStatus ps ON ps.Id = dr.ProcessingStatusId
            LEFT JOIN LatestAnalysis da ON da.ReportId = dr.Id AND da.rn = 1
            LEFT JOIN dbo.DefectType dt ON dt.Id = da.MainDefectTypeId
            {filter_sql}
            """,
            filter_params,
        )
        row = cursor.fetchone()
        return int(row.Total if row else 0)
    finally:
        conn.close()


@app.get("/")
def root() -> dict[str, str]:
    return {
        "message": "Sidewalk map defects API is running",
        "defects": "/defects",
        "docs": "/docs",
    }


@app.get("/health")
def health() -> dict[str, str]:
    try:
        conn = get_connection()
        conn.close()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Database connection failed: {exc}") from exc
    return {"status": "ok"}


@app.get("/defects")
def get_defects(
    status: Optional[list[str]] = Query(
        default=["Analyzed"],
        description="ProcessingStatus.Code. Pass an empty value to return all statuses.",
    ),
    captured_date: Optional[date] = Query(
        default=None,
        description="Exact CapturedAt date in YYYY-MM-DD format.",
    ),
    captured_date_from: Optional[date] = Query(default=None),
    captured_date_to: Optional[date] = Query(default=None),
    district: Optional[list[str]] = Query(default=None),
    defect_type: Optional[list[str]] = Query(default=None),
    overall_status: Optional[list[str]] = Query(default=None),
    defect_pair: Optional[list[str]] = Query(default=None),
    limit: int = Query(default=1000, ge=1, le=10000),
    offset: int = Query(default=0, ge=0),
) -> list[dict[str, Any]]:
    try:
        return fetch_map_defects(
            status=status,
            captured_date=captured_date,
            captured_date_from=captured_date_from,
            captured_date_to=captured_date_to,
            districts=district,
            defect_types=defect_type,
            overall_statuses=overall_status,
            defect_pairs=defect_pair,
            limit=limit,
            offset=offset,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/defects/count")
def get_defects_count(
    status: Optional[list[str]] = Query(default=["Analyzed"]),
    captured_date: Optional[date] = Query(default=None),
    captured_date_from: Optional[date] = Query(default=None),
    captured_date_to: Optional[date] = Query(default=None),
    district: Optional[list[str]] = Query(default=None),
    defect_type: Optional[list[str]] = Query(default=None),
    overall_status: Optional[list[str]] = Query(default=None),
    defect_pair: Optional[list[str]] = Query(default=None),
) -> dict[str, int]:
    try:
        return {
            "count": count_map_defects(
                status=status,
                captured_date=captured_date,
                captured_date_from=captured_date_from,
                captured_date_to=captured_date_to,
                districts=district,
                defect_types=defect_type,
                overall_statuses=overall_status,
                defect_pairs=defect_pair,
            )
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/defects.json")
def get_defects_json(
    status: Optional[list[str]] = Query(default=["Analyzed"]),
    captured_date: Optional[date] = Query(default=None),
    captured_date_from: Optional[date] = Query(default=None),
    captured_date_to: Optional[date] = Query(default=None),
    district: Optional[list[str]] = Query(default=None),
    defect_type: Optional[list[str]] = Query(default=None),
    overall_status: Optional[list[str]] = Query(default=None),
    defect_pair: Optional[list[str]] = Query(default=None),
    limit: int = Query(default=1000, ge=1, le=10000),
    offset: int = Query(default=0, ge=0),
) -> list[dict[str, Any]]:
    return get_defects(
        status=status,
        captured_date=captured_date,
        captured_date_from=captured_date_from,
        captured_date_to=captured_date_to,
        district=district,
        defect_type=defect_type,
        overall_status=overall_status,
        defect_pair=defect_pair,
        limit=limit,
        offset=offset,
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("map_defects_api:app", host="127.0.0.1", port=8766, reload=True)
