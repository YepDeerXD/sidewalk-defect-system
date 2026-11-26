import json
from pathlib import Path
from typing import Optional, Dict, Any, List

import pyodbc

import os
CONNECTION_STRING = os.environ.get("SQLSERVER_CONNECTION_STRING", "")

def get_connection():
    return pyodbc.connect(CONNECTION_STRING)

def get_lookup_id(cursor, table_name: str, code: str) -> int:
    cursor.execute(f"SELECT Id FROM dbo.{table_name} WHERE Code = ?", code)
    row = cursor.fetchone()
    if row is None:
        raise ValueError(f"В таблице {table_name} не найден Code = {code}")
    return int(row.Id)

def insert_defect_report(
    request_guid: str,
    address: str,
    latitude: float,
    longitude: float,
    captured_at: Optional[str],
) -> int:
    conn = get_connection()
    cursor = conn.cursor()
    try:
        status_id = get_lookup_id(cursor, "ProcessingStatus", "Processing")

        # Message намеренно НЕ используется.
        # Поле Message в БД nullable, поэтому при INSERT оно останется NULL.
        cursor.execute("""
            INSERT INTO dbo.DefectReport (
                RequestGuid,
                Address,
                Latitude,
                Longitude,
                CapturedAt,
                ReceivedAt,
                ProcessingStatusId
            )
            OUTPUT INSERTED.Id
            VALUES (
                CONVERT(uniqueidentifier, ?),
                ?,
                ?,
                ?,
                CASE
                    WHEN ? IS NULL OR ? = '' THEN NULL
                    ELSE TRY_CONVERT(datetime2, ?)
                END,
                SYSDATETIME(),
                ?
            )
        """, (
            request_guid,
            address,
            latitude,
            longitude,
            captured_at,
            captured_at,
            captured_at,
            status_id,
        ))

        report_id = int(cursor.fetchone()[0])
        conn.commit()
        return report_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def update_report_status(report_id: int, status_code: str):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        status_id = get_lookup_id(cursor, "ProcessingStatus", status_code)
        cursor.execute(
            "UPDATE dbo.DefectReport SET ProcessingStatusId = ? WHERE Id = ?",
            (status_id, report_id)
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def insert_report_photo(
    report_id: int,
    photo_type_code: str,
    file_path: str,
    mime_type: str,
    extension: str,
    size_bytes: Optional[int],
):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        photo_type_id = get_lookup_id(cursor, "PhotoType", photo_type_code)
        cursor.execute("""
            INSERT INTO dbo.ReportPhoto (
                ReportId,
                PhotoTypeId,
                FilePath,
                MimeType,
                Extension,
                SizeBytes,
                CreatedAt
            )
            VALUES (?, ?, ?, ?, ?, ?, SYSDATETIME())
        """, (
            report_id,
            photo_type_id,
            file_path,
            mime_type,
            extension,
            size_bytes,
        ))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def insert_defect_analysis(report_id: int, analysis_result: Dict[str, Any]) -> int:
    conn = get_connection()
    cursor = conn.cursor()
    try:
        dominant_class = analysis_result.get("dominant_class")
        main_defect_type_id = None

        if dominant_class:
            main_defect_type_id = get_lookup_id(cursor, "DefectType", dominant_class)

        raw_json = json.dumps(analysis_result, ensure_ascii=False)

        cursor.execute("""
            INSERT INTO dbo.DefectAnalysis (
                ReportId,
                MainDefectTypeId,
                OverallScore,
                OverallStatus,
                TotalDefectAreaPercent,
                AnalyzedAt,
                RawJson
            )
            OUTPUT INSERTED.Id
            VALUES (?, ?, ?, ?, ?, SYSDATETIME(), ?)
        """, (
            report_id,
            main_defect_type_id,
            analysis_result.get("overall_score"),
            analysis_result.get("overall_status"),
            analysis_result.get("total_defect_area_percent"),
            raw_json,
        ))

        analysis_id = int(cursor.fetchone()[0])
        conn.commit()
        return analysis_id
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def insert_defect_counts(analysis_id: int, defect_counts: Dict[str, int]):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        for defect_code, count in defect_counts.items():
            defect_type_id = get_lookup_id(cursor, "DefectType", defect_code)
            cursor.execute("""
                INSERT INTO dbo.AnalysisDefectCount (
                    AnalysisId,
                    DefectTypeId,
                    Count
                )
                VALUES (?, ?, ?)
            """, (
                analysis_id,
                defect_type_id,
                int(count),
            ))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def insert_recommendations(analysis_id: int, recommendations: List[str]):
    conn = get_connection()
    cursor = conn.cursor()
    try:
        for index, text in enumerate(recommendations, start=1):
            cursor.execute("""
                INSERT INTO dbo.AnalysisRecommendation (
                    AnalysisId,
                    Text,
                    SortOrder
                )
                VALUES (?, ?, ?)
            """, (
                analysis_id,
                text,
                index,
            ))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def save_full_analysis_to_sql_server(
    report_id: int,
    result_photo_path: str,
    analysis_result: Dict[str, Any],
):
    result_path = Path(result_photo_path)

    insert_report_photo(
        report_id=report_id,
        photo_type_code="result",
        file_path=str(result_path),
        mime_type="image/jpeg",
        extension=result_path.suffix.lower(),
        size_bytes=result_path.stat().st_size if result_path.exists() else None,
    )

    analysis_id = insert_defect_analysis(
        report_id=report_id,
        analysis_result=analysis_result,
    )

    insert_defect_counts(
        analysis_id=analysis_id,
        defect_counts=analysis_result.get("defect_counts", {}),
    )

    insert_recommendations(
        analysis_id=analysis_id,
        recommendations=analysis_result.get("recommendations", []),
    )

    update_report_status(report_id, "Analyzed")
