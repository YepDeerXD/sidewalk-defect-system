import uuid
import json
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Query, BackgroundTasks
from fastapi.responses import JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image

try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
    HEIF_SUPPORT = True
except ImportError:
    HEIF_SUPPORT = False

from db_sqlserver import (
    get_connection,
    insert_defect_report,
    insert_report_photo,
    save_full_analysis_to_sql_server,
    update_report_status,
)

from map_defects_api import count_map_defects, fetch_map_defects


BASE_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = BASE_DIR / "frontend"

SERVER_DATA_DIR = BASE_DIR / "server_data"
PHOTO_DIR = SERVER_DATA_DIR / "photos"
ORIGINAL_DIR = PHOTO_DIR / "original"
PROCESSED_DIR = PHOTO_DIR / "processed"
RESULT_DIR = PHOTO_DIR / "result"

ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"}

# ============================================================
# ЯНДЕКС ГЕОКОДЕР
# ============================================================
# ВСТАВЬ API-КЛЮЧ СЮДА.
# Важно: ключ хранится на сервере, а не во frontend/script.js,
# чтобы он не был виден пользователю в браузере.
YANDEX_GEOCODER_API_KEY = __import__("os").environ.get("YANDEX_GEOCODER_API_KEY", "")

YANDEX_GEOCODER_URL = "https://geocode-maps.yandex.ru/v1/"

# Центр Калининграда. Используется, чтобы Яндекс искал адреса
# преимущественно в Калининграде, а не в другом городе.
KALININGRAD_CENTER_LON = 20.5109
KALININGRAD_CENTER_LAT = 54.7104

SERVER_DATA_DIR.mkdir(parents=True, exist_ok=True)
PHOTO_DIR.mkdir(parents=True, exist_ok=True)
ORIGINAL_DIR.mkdir(parents=True, exist_ok=True)
PROCESSED_DIR.mkdir(parents=True, exist_ok=True)
RESULT_DIR.mkdir(parents=True, exist_ok=True)

# YOLO-модель и вычислительные ресурсы не стоит нагружать параллельными
# predict-запусками. Обращения принимаются быстро, а анализ выполняется
# в фоне последовательно.
ANALYSIS_LOCK = threading.Lock()

app = FastAPI(
    title="Sidewalk Defect Monitoring API",
    description="Локальный сервер: сайт → фото → нейросеть → SQL Server + API для карты",
    version="0.9.0",
)

if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")


def generate_request_id() -> str:
    return str(uuid.uuid4())


def check_file_extension(filename: str) -> str:
    ext = Path(filename).suffix.lower()

    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail="Недопустимый формат файла. Разрешены: .jpg, .jpeg, .png, .webp, .heic, .heif",
        )

    if ext in {".heic", ".heif"} and not HEIF_SUPPORT:
        raise HTTPException(
            status_code=500,
            detail="Сервер получил HEIC/HEIF-фото, но поддержка этого формата не установлена. Выполните: pip install pillow-heif",
        )

    return ext


def save_original_photo(file: UploadFile, request_id: str, extension: str) -> Path:
    filename = f"{request_id}_original{extension}"
    file_path = ORIGINAL_DIR / filename

    with open(file_path, "wb") as buffer:
        buffer.write(file.file.read())

    return file_path


def convert_to_jpeg(original_path: Path, request_id: str) -> Path:
    processed_filename = f"{request_id}_processed.jpg"
    processed_path = PROCESSED_DIR / processed_filename

    try:
        image = Image.open(original_path)
        image = image.convert("RGB")
        image.save(processed_path, "JPEG", quality=95)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Ошибка обработки изображения: {str(e)}")

    return processed_path


def get_mime_type(path: Path) -> str:
    ext = path.suffix.lower()

    if ext in [".jpg", ".jpeg"]:
        return "image/jpeg"
    if ext == ".png":
        return "image/png"
    if ext == ".webp":
        return "image/webp"
    if ext == ".heic":
        return "image/heic"
    if ext == ".heif":
        return "image/heif"

    return "application/octet-stream"


def request_yandex_geocoder(params: dict[str, Any]) -> dict[str, Any]:
    """
    Выполняет запрос к Яндекс Геокодеру.

    Ключ не передаётся во frontend: браузер обращается к локальному server.py,
    а server.py уже сам делает запрос в Яндекс.
    """
    query = urlencode(params)
    url = f"{YANDEX_GEOCODER_URL}?{query}"

    request = Request(
        url,
        headers={"User-Agent": "SidewalkDefectPrototype/1.0"},
    )

    with urlopen(request, timeout=10) as response:
        raw = response.read().decode("utf-8")
        return json.loads(raw)


def extract_yandex_geo_object(data: dict[str, Any]) -> Optional[dict[str, Any]]:
    """
    Достаёт из ответа Яндекс Геокодера первый найденный объект.

    Point.pos в ответе Яндекса приходит в формате:
    "долгота широта".
    Для Leaflet и frontend возвращаем отдельно:
    lat — широта, lng — долгота.
    """
    try:
        members = data["response"]["GeoObjectCollection"]["featureMember"]
    except (KeyError, TypeError):
        return None

    if not members:
        return None

    try:
        geo_object = members[0]["GeoObject"]
        metadata = geo_object["metaDataProperty"]["GeocoderMetaData"]
        lon_str, lat_str = geo_object["Point"]["pos"].split(" ")

        address_block = metadata.get("Address", {})
        formatted_address = address_block.get("formatted") or metadata.get("text") or ""

        return {
            "lat": float(lat_str),
            "lng": float(lon_str),
            "address": formatted_address,
            "precision": metadata.get("precision"),
            "kind": metadata.get("kind"),
            "raw_text": metadata.get("text"),
        }
    except (KeyError, TypeError, ValueError):
        return None


def is_yandex_geocoder_configured() -> bool:
    return bool(YANDEX_GEOCODER_API_KEY) and YANDEX_GEOCODER_API_KEY != "ВСТАВЬ_СЮДА_СВОЙ_API_КЛЮЧ"


def save_initial_data_to_sql_server(
    request_id: str,
    address: str,
    latitude: float,
    longitude: float,
    captured_at: Optional[str],
    original_path: Path,
    processed_path: Path,
) -> int:
    report_id = insert_defect_report(
        request_guid=request_id,
        address=address,
        latitude=latitude,
        longitude=longitude,
        captured_at=captured_at,
    )

    insert_report_photo(
        report_id=report_id,
        photo_type_code="original",
        file_path=str(original_path),
        mime_type=get_mime_type(original_path),
        extension=original_path.suffix.lower(),
        size_bytes=original_path.stat().st_size if original_path.exists() else None,
    )

    insert_report_photo(
        report_id=report_id,
        photo_type_code="processed",
        file_path=str(processed_path),
        mime_type="image/jpeg",
        extension=".jpg",
        size_bytes=processed_path.stat().st_size if processed_path.exists() else None,
    )

    return report_id


def build_clean_api_response(
    request_id: str,
    address: str,
    latitude: float,
    longitude: float,
    captured_at: Optional[str],
    original_path: Path,
    processed_path: Path,
    analysis_result: dict,
):
    return {
        "status": "success",
        "request_id": request_id,
        "address": address,
        "latitude": latitude,
        "longitude": longitude,
        "captured_at": captured_at,
        "photos": {
            "original": str(original_path),
            "processed": str(processed_path),
            "result": analysis_result.get("result_photo_path"),
        },
        "analysis": {
            "main_defect_type": analysis_result.get("main_defect_type"),
            "overall_score": analysis_result.get("overall_score"),
            "overall_status": analysis_result.get("overall_status"),
            "total_defect_area_percent": analysis_result.get("total_defect_area_percent"),
            "defect_counts": analysis_result.get("defect_counts"),
            "recommendations": analysis_result.get("recommendations"),
        },
    }


def build_received_api_response(
    request_id: str,
    report_id: int,
    address: str,
    latitude: float,
    longitude: float,
    captured_at: Optional[str],
    original_path: Path,
    processed_path: Path,
) -> dict[str, Any]:
    """
    Ответ на POST /requests после первичного приёма обращения.

    Важно:
    этот ответ возвращается сразу после сохранения исходных данных,
    original-файла и processed-файла. Нейросетевой анализ выполняется
    отдельно в фоне, поэтому пользователь не ждёт завершения YOLO.
    """
    return {
        "status": "received",
        "message": "Обращение получено и поставлено в очередь на автоматический анализ.",
        "request_id": request_id,
        "report_id": report_id,
        "address": address,
        "latitude": latitude,
        "longitude": longitude,
        "captured_at": captured_at,
        "processing_status": "Processing",
        "photos": {
            "original": str(original_path),
            "processed": str(processed_path),
            "result": None,
        },
    }


def process_report_analysis_background(
    report_id: int,
    request_id: str,
    processed_path: Path,
) -> None:
    """
    Фоновая обработка обращения.

    При ошибке статус обращения переводится в AnalysisFailed,
    чтобы запись не зависала в Processing.
    """
    try:
        with ANALYSIS_LOCK:
            from analysis_module import analyze_image

            analysis_result = analyze_image(
                processed_photo_path=processed_path,
                request_id=request_id,
                result_dir=RESULT_DIR,
            )

            save_full_analysis_to_sql_server(
                report_id=report_id,
                result_photo_path=analysis_result["result_photo_path"],
                analysis_result=analysis_result,
            )

    except Exception:
        try:
            update_report_status(report_id, "AnalysisFailed")
        except Exception:
            pass


def format_api_datetime(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def format_display_datetime(value: Any) -> str:
    if isinstance(value, datetime):
        return value.strftime("%d.%m.%Y %H:%M")
    return str(value or "")


def get_processing_status_id(cursor, status_code: str) -> int:
    cursor.execute("SELECT Id FROM dbo.ProcessingStatus WHERE Code = ?", status_code)
    row = cursor.fetchone()
    if row is None:
        raise ValueError(f"В таблице ProcessingStatus не найден Code = {status_code}")
    return int(row.Id)


def ensure_processing_status(cursor, status_code: str, status_name: str) -> int:
    cursor.execute("SELECT Id FROM dbo.ProcessingStatus WHERE Code = ?", status_code)
    row = cursor.fetchone()
    if row is not None:
        return int(row.Id)

    cursor.execute(
        """
        INSERT INTO dbo.ProcessingStatus (Code, Name)
        OUTPUT INSERTED.Id
        VALUES (?, ?)
        """,
        status_code,
        status_name,
    )
    return int(cursor.fetchone()[0])


def try_int(value: Any) -> Optional[int]:
    try:
        if value is None or str(value).strip() == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def try_uuid_text(value: Any) -> Optional[str]:
    try:
        if value is None or str(value).strip() == "":
            return None
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError):
        return None


def resolve_defect_report_id(cursor, identifier: str) -> Optional[int]:
    request_guid = try_uuid_text(identifier)
    if request_guid is not None:
        cursor.execute(
            "SELECT Id FROM dbo.DefectReport WHERE RequestGuid = CONVERT(uniqueidentifier, ?)",
            request_guid,
        )
    else:
        report_id = try_int(identifier)
        if report_id is None:
            return None
        cursor.execute("SELECT Id FROM dbo.DefectReport WHERE Id = ?", report_id)

    row = cursor.fetchone()
    return int(row.Id) if row is not None else None


def resolve_defect_photo(cursor, identifier: str, photo_type_codes: list[str]) -> tuple[Path, str]:
    report_id = resolve_defect_report_id(cursor, identifier)
    if report_id is None:
        raise HTTPException(status_code=404, detail="Дефект не найден")

    placeholders = ", ".join("?" for _ in photo_type_codes)
    order_sql = " ".join(
        f"WHEN pt.Code = ? THEN {index}"
        for index, _code in enumerate(photo_type_codes)
    )
    cursor.execute(
        f"""
        SELECT rp.FilePath, rp.MimeType
        FROM dbo.ReportPhoto rp
        JOIN dbo.PhotoType pt ON pt.Id = rp.PhotoTypeId
        WHERE rp.ReportId = ?
          AND pt.Code IN ({placeholders})
        ORDER BY CASE {order_sql} ELSE 999 END, rp.Id DESC
        """,
        report_id,
        *photo_type_codes,
        *photo_type_codes,
    )
    rows = cursor.fetchall()
    for row in rows:
        file_path = Path(str(row.FilePath))
        if not file_path.is_absolute():
            file_path = BASE_DIR / file_path
        if file_path.exists() and file_path.is_file():
            return file_path, str(row.MimeType or "application/octet-stream")

    raise HTTPException(status_code=404, detail="Фото дефекта не найдено")


def get_defect_photo_response(identifier: str, photo_type_codes: list[str]) -> FileResponse:
    conn = get_connection()
    cursor = conn.cursor()
    try:
        file_path, mime_type = resolve_defect_photo(cursor, identifier, photo_type_codes)
        return FileResponse(file_path, media_type=mime_type, filename=file_path.name)
    finally:
        conn.close()


def load_restoration_request_row(cursor, request_guid: str) -> dict[str, Any]:
    cursor.execute(
        """
        SELECT
            rr.Id,
            CONVERT(nvarchar(36), rr.RequestGuid) AS RequestGuid,
            rr.RequestTypeCode,
            rr.Title,
            rr.Body,
            rr.Street,
            rr.District,
            rr.FullReplacement,
            rr.Status,
            rr.CreatedAt,
            rr.DeletedAt,
            rr.DeletedBy,
            rr.DeletedByOperatorId,
            rr.DeleteReason,
            rr.ResponsiblePersonId,
            rp.FullName AS ResponsibleFullName,
            rr.RawJson
        FROM dbo.RestorationRequest rr
        LEFT JOIN dbo.RestorationResponsiblePerson rp ON rp.Id = rr.ResponsiblePersonId
        WHERE rr.RequestGuid = CONVERT(uniqueidentifier, ?)
        """,
        request_guid,
    )
    row = cursor.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Запрос на восстановление не найден")

    raw_payload = {}
    if row.RawJson:
        try:
            raw_payload = json.loads(row.RawJson)
        except (TypeError, json.JSONDecodeError):
            raw_payload = {}

    result = dict(raw_payload) if isinstance(raw_payload, dict) else {}
    result.update(
        {
            "id": str(row.RequestGuid),
            "db_id": int(row.Id),
            "request_type": row.RequestTypeCode,
            "title": row.Title,
            "body": row.Body or "",
            "street": row.Street or "",
            "district": row.District or "",
            "full_replacement": bool(row.FullReplacement),
            "status": row.Status,
            "created_at": format_api_datetime(row.CreatedAt),
            "created_at_display": format_display_datetime(row.CreatedAt),
            "deleted_at": format_api_datetime(row.DeletedAt),
            "deleted_by": row.DeletedBy,
            "deleted_by_operator_id": int(row.DeletedByOperatorId) if row.DeletedByOperatorId is not None else None,
            "delete_reason": row.DeleteReason,
            "responsible_person_id": int(row.ResponsiblePersonId) if row.ResponsiblePersonId is not None else None,
            "responsible_fio": row.ResponsibleFullName or "",
        }
    )
    return result


def ensure_restoration_operator(cursor, full_name: str) -> Optional[int]:
    full_name = str(full_name or "").strip()
    if not full_name:
        return None

    cursor.execute("SELECT Id FROM dbo.RestorationOperator WHERE FullName = ?", full_name)
    row = cursor.fetchone()
    if row is not None:
        return int(row.Id)

    cursor.execute(
        """
        INSERT INTO dbo.RestorationOperator (FullName)
        OUTPUT INSERTED.Id
        VALUES (?)
        """,
        full_name,
    )
    return int(cursor.fetchone()[0])


def ensure_restoration_responsible_person(cursor, full_name: str) -> Optional[int]:
    full_name = str(full_name or "").strip()
    if not full_name:
        return None

    cursor.execute("SELECT Id FROM dbo.RestorationResponsiblePerson WHERE FullName = ?", full_name)
    row = cursor.fetchone()
    if row is not None:
        return int(row.Id)

    cursor.execute(
        """
        INSERT INTO dbo.RestorationResponsiblePerson (FullName, CreatedAt)
        OUTPUT INSERTED.Id
        VALUES (?, SYSDATETIME())
        """,
        full_name,
    )
    return int(cursor.fetchone()[0])


@app.get("/")
def site():
    index_path = FRONTEND_DIR / "index.html"

    if index_path.exists():
        return FileResponse(index_path)

    return {
        "message": "Сервер работает, но frontend/index.html не найден",
        "docs": "Открой http://127.0.0.1:8765/docs",
        "requests": "/requests",
        "defects": "/defects",
    }




@app.get("/favicon.png", include_in_schema=False)
def favicon_png():
    favicon_path = FRONTEND_DIR / "favicon.png"

    if not favicon_path.exists():
        raise HTTPException(status_code=404, detail="favicon.png не найден в папке frontend")

    return FileResponse(
        favicon_path,
        media_type="image/png",
    )


@app.get("/favicon.ico", include_in_schema=False)
def favicon_ico():
    """
    Некоторые браузеры автоматически запрашивают /favicon.ico.
    Чтобы не было 404 в консоли, отдаём тот же PNG-файл.
    """
    favicon_path = FRONTEND_DIR / "favicon.png"

    if not favicon_path.exists():
        raise HTTPException(status_code=404, detail="favicon.png не найден в папке frontend")

    return FileResponse(
        favicon_path,
        media_type="image/png",
    )


@app.get("/api")
def api_root():
    return {
        "message": "Сервер работает",
        "docs": "Открой http://127.0.0.1:8765/docs",
        "requests": "/requests",
        "defects": "/defects",
        "geocode": "/api/geocode?address=проспект Мира, 2",
        "reverse_geocode": "/api/reverse-geocode?lat=54.7104&lng=20.5109",
        "heif_support": HEIF_SUPPORT,
    }


@app.get("/health")
def health() -> dict[str, str]:
    try:
        conn = get_connection()
        conn.close()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Database connection failed: {exc}") from exc
    return {"status": "ok"}



@app.get("/api/geocode")
def geocode_address(address: str = Query(..., min_length=2)) -> dict[str, Any]:
    """
    Прямое геокодирование:
    адрес -> координаты.

    Используется, когда пользователь вводит адрес вручную
    и нажимает кнопку поиска адреса на карте.
    """
    if not is_yandex_geocoder_configured():
        return {
            "ok": False,
            "message": "API-ключ Яндекс Геокодера не настроен на сервере.",
        }

    clean_address = address.strip()

    # Добавляем город, чтобы запрос вида "проспект Мира, 2"
    # не искался в другом регионе.
    query_address = f"Россия, Калининград, {clean_address}"

    params = {
        "apikey": YANDEX_GEOCODER_API_KEY,
        "geocode": query_address,
        "format": "json",
        "lang": "ru_RU",
        "results": 1,

        # Ограничиваем поиск областью вокруг Калининграда.
        "ll": f"{KALININGRAD_CENTER_LON},{KALININGRAD_CENTER_LAT}",
        "spn": "0.45,0.35",
        "rspn": 1,
    }

    try:
        data = request_yandex_geocoder(params)
        result = extract_yandex_geo_object(data)
    except Exception as exc:
        return {
            "ok": False,
            "message": f"Ошибка геокодирования: {exc}",
        }

    if not result:
        return {
            "ok": False,
            "message": "Адрес не найден. Поставьте точку на карте вручную.",
        }

    precision = result.get("precision")

    # exact / number / near — хорошие варианты для пользовательской формы.
    # Если точность хуже, координаты всё равно отдаём, но просим проверить точку.
    needs_manual_check = precision not in {"exact", "number", "near"}

    return {
        "ok": True,
        "needs_manual_check": needs_manual_check,
        "message": (
            "Адрес найден неточно. Проверьте точку на карте вручную."
            if needs_manual_check
            else "Адрес найден."
        ),
        **result,
    }


@app.get("/api/reverse-geocode")
def reverse_geocode(lat: float, lng: float) -> dict[str, Any]:
    """
    Обратное геокодирование:
    координаты -> адрес.

    Используется, когда пользователь ставит точку на карте
    или перетаскивает маркер.
    """
    if not is_yandex_geocoder_configured():
        return {
            "ok": False,
            "message": "API-ключ Яндекс Геокодера не настроен на сервере.",
        }

    params = {
        "apikey": YANDEX_GEOCODER_API_KEY,
        "geocode": f"{lng},{lat}",
        "format": "json",
        "lang": "ru_RU",
        "results": 1,
    }

    try:
        data = request_yandex_geocoder(params)
        result = extract_yandex_geo_object(data)
    except Exception as exc:
        return {
            "ok": False,
            "message": f"Ошибка обратного геокодирования: {exc}",
        }

    if not result:
        return {
            "ok": False,
            "message": "Адрес по точке не найден.",
        }

    return {
        "ok": True,
        "needs_manual_check": False,
        "message": "Адрес найден.",
        **result,
    }


@app.get("/defects")
def get_defects(
    status: Optional[list[str]] = Query(default=["Analyzed"], description="ProcessingStatus.Code. Pass an empty value to return all statuses."),
    captured_date: Optional[date] = Query(default=None, description="Exact CapturedAt date in YYYY-MM-DD format."),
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


@app.get("/defects/{identifier}/photo")
def get_defect_photo_by_path(identifier: str) -> FileResponse:
    return get_defect_photo_response(identifier, ["processed", "original"])


@app.get("/defects/{identifier}/result-photo")
def get_defect_result_photo_by_path(identifier: str) -> FileResponse:
    return get_defect_photo_response(identifier, ["result"])


@app.get("/defects/photo")
def get_defect_photo_by_query(request_id: str = Query(...)) -> FileResponse:
    return get_defect_photo_response(request_id, ["processed", "original"])


@app.get("/defects/result-photo")
def get_defect_result_photo_by_query(request_id: str = Query(...)) -> FileResponse:
    return get_defect_photo_response(request_id, ["result"])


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


@app.get("/restoration-requests")
def get_restoration_requests(include_deleted: bool = Query(default=False)) -> list[dict[str, Any]]:
    conn = get_connection()
    cursor = conn.cursor()
    try:
        where_sql = "" if include_deleted else "WHERE DeletedAt IS NULL"
        cursor.execute(
            f"""
            SELECT CONVERT(nvarchar(36), RequestGuid) AS RequestGuid
            FROM dbo.RestorationRequest
            {where_sql}
            ORDER BY CreatedAt DESC, Id DESC
            """
        )
        request_ids = [str(row.RequestGuid) for row in cursor.fetchall()]
        return [load_restoration_request_row(cursor, request_id) for request_id in request_ids]
    finally:
        conn.close()


@app.get("/restoration-operators")
def get_restoration_operators() -> list[str]:
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT FullName
            FROM dbo.RestorationOperator
            ORDER BY FullName
            """
        )
        return [str(row.FullName) for row in cursor.fetchall()]
    finally:
        conn.close()


@app.get("/restoration-responsible-persons")
def get_restoration_responsible_persons() -> list[str]:
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT FullName
            FROM dbo.RestorationResponsiblePerson
            ORDER BY FullName
            """
        )
        return [str(row.FullName) for row in cursor.fetchall()]
    finally:
        conn.close()


@app.post("/restoration-requests")
def create_restoration_request(payload: dict[str, Any]) -> dict[str, Any]:
    request_id = try_uuid_text(payload.get("id")) or str(uuid.uuid4())
    title = str(payload.get("title") or "Запрос на восстановление").strip()
    body = str(payload.get("body") or "").strip()
    street = str(payload.get("street") or "").strip()
    district = str(payload.get("district") or "").strip()
    full_replacement = bool(payload.get("full_replacement"))
    defects = payload.get("defects") if isinstance(payload.get("defects"), list) else []
    raw_json = json.dumps({**payload, "id": request_id}, ensure_ascii=False, default=str)

    conn = get_connection()
    cursor = conn.cursor()
    try:
        waiting_for_repair_status_id = get_processing_status_id(cursor, "WaitingForRepair")

        cursor.execute(
            """
            INSERT INTO dbo.RestorationRequest (
                RequestGuid,
                RequestTypeCode,
                Title,
                Body,
                Street,
                District,
                FullReplacement,
                Status,
                CreatedAt,
                RawJson
            )
            OUTPUT INSERTED.Id
            VALUES (
                CONVERT(uniqueidentifier, ?),
                N'restoration',
                ?,
                ?,
                ?,
                ?,
                ?,
                N'отправлен',
                SYSDATETIME(),
                ?
            )
            """,
            request_id,
            title,
            body,
            street,
            district,
            1 if full_replacement else 0,
            raw_json,
        )
        restoration_request_db_id = int(cursor.fetchone()[0])

        updated_report_ids: set[int] = set()
        for defect in defects:
            if not isinstance(defect, dict):
                continue

            defect_report_id = try_int(defect.get("id"))
            defect_request_guid = try_uuid_text(defect.get("request_id"))

            if defect_report_id is None and defect_request_guid is not None:
                cursor.execute(
                    "SELECT Id FROM dbo.DefectReport WHERE RequestGuid = CONVERT(uniqueidentifier, ?)",
                    defect_request_guid,
                )
                row = cursor.fetchone()
                if row is not None:
                    defect_report_id = int(row.Id)

            if defect_request_guid is None and defect_report_id is not None:
                cursor.execute(
                    "SELECT CONVERT(nvarchar(36), RequestGuid) AS RequestGuid FROM dbo.DefectReport WHERE Id = ?",
                    defect_report_id,
                )
                row = cursor.fetchone()
                if row is not None:
                    defect_request_guid = str(row.RequestGuid)

            cursor.execute(
                """
                INSERT INTO dbo.RestorationRequestDefect (
                    RestorationRequestId,
                    DefectReportId,
                    DefectRequestGuid,
                    DefectSnapshot
                )
                VALUES (
                    ?,
                    ?,
                    CASE WHEN ? IS NULL THEN NULL ELSE CONVERT(uniqueidentifier, ?) END,
                    ?
                )
                """,
                restoration_request_db_id,
                defect_report_id,
                defect_request_guid,
                defect_request_guid,
                json.dumps(defect, ensure_ascii=False, default=str),
            )

            if defect_report_id is not None:
                updated_report_ids.add(defect_report_id)

        for report_id in sorted(updated_report_ids):
            cursor.execute(
                "UPDATE dbo.DefectReport SET ProcessingStatusId = ? WHERE Id = ?",
                waiting_for_repair_status_id,
                report_id,
            )

        conn.commit()
        result = load_restoration_request_row(cursor, request_id)
        result["updated_defect_report_ids"] = sorted(updated_report_ids)
        return result
    except HTTPException:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Ошибка создания запроса на восстановление: {exc}") from exc
    finally:
        conn.close()


def update_restoration_request_status_impl(request_id: str, payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    request_guid = try_uuid_text(request_id)
    if request_guid is None:
        raise HTTPException(status_code=400, detail="Некорректный id запроса")

    payload = payload or {}
    status = str(payload.get("status") or "").strip()
    if not status:
        raise HTTPException(status_code=400, detail="Не указан новый статус запроса")
    status_aliases = {
        "restored": "Исполнено",
        "completed": "Исполнено",
        "восстановлено": "Исполнено",
        "восстановленно": "Исполнено",
        "исполнено": "Исполнено",
    }
    status = status_aliases.get(status.lower(), status)

    conn = get_connection()
    cursor = conn.cursor()
    try:
        updated_defect_report_ids: list[int] = []
        cursor.execute(
            """
            UPDATE dbo.RestorationRequest
            SET Status = ?
            WHERE RequestGuid = CONVERT(uniqueidentifier, ?)
            """,
            status,
            request_guid,
        )
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Запрос на восстановление не найден")

        if status.lower() == "исполнено":
            fixed_status_id = ensure_processing_status(cursor, "Fixed", "Исправлено")
            cursor.execute(
                """
                SELECT DISTINCT DefectReportId
                FROM dbo.RestorationRequestDefect
                WHERE RestorationRequestId = (
                    SELECT Id
                    FROM dbo.RestorationRequest
                    WHERE RequestGuid = CONVERT(uniqueidentifier, ?)
                )
                  AND DefectReportId IS NOT NULL
                """,
                request_guid,
            )
            updated_defect_report_ids = [int(row.DefectReportId) for row in cursor.fetchall()]

            for defect_report_id in updated_defect_report_ids:
                cursor.execute(
                    "UPDATE dbo.DefectReport SET ProcessingStatusId = ? WHERE Id = ?",
                    fixed_status_id,
                    defect_report_id,
                )

        conn.commit()
        result = load_restoration_request_row(cursor, request_guid)
        result["updated_defect_report_ids"] = updated_defect_report_ids
        return result
    except HTTPException:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Ошибка обновления статуса запроса: {exc}") from exc
    finally:
        conn.close()


@app.patch("/restoration-requests/{request_id}")
def patch_restoration_request(request_id: str, payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    return update_restoration_request_status_impl(request_id, payload)


@app.put("/restoration-requests/{request_id}")
def put_restoration_request(request_id: str, payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    return update_restoration_request_status_impl(request_id, payload)


@app.post("/restoration-requests/{request_id}/status")
def post_restoration_request_status(request_id: str, payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    return update_restoration_request_status_impl(request_id, payload)


@app.post("/restoration-requests/{request_id}/responsible")
def assign_restoration_request_responsible(request_id: str, payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    request_guid = try_uuid_text(request_id)
    if request_guid is None:
        raise HTTPException(status_code=400, detail="Некорректный id запроса")

    payload = payload or {}
    full_name = str(payload.get("full_name") or payload.get("responsible_fio") or "").strip()
    if not full_name:
        raise HTTPException(status_code=400, detail="Не указано ФИО ответственного")

    conn = get_connection()
    cursor = conn.cursor()
    try:
        responsible_person_id = ensure_restoration_responsible_person(cursor, full_name)
        cursor.execute(
            """
            UPDATE dbo.RestorationRequest
            SET ResponsiblePersonId = ?
            WHERE RequestGuid = CONVERT(uniqueidentifier, ?)
            """,
            responsible_person_id,
            request_guid,
        )
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Запрос на восстановление не найден")

        conn.commit()
        return load_restoration_request_row(cursor, request_guid)
    except HTTPException:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Ошибка назначения ответственного: {exc}") from exc
    finally:
        conn.close()


@app.delete("/restoration-requests/{request_id}")
def delete_restoration_request(request_id: str, payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    request_guid = try_uuid_text(request_id)
    if request_guid is None:
        raise HTTPException(status_code=400, detail="Некорректный id запроса")

    payload = payload or {}
    operator_fio = str(payload.get("operator_fio") or "").strip()
    reason = str(payload.get("reason") or "").strip()

    conn = get_connection()
    cursor = conn.cursor()
    try:
        operator_id = ensure_restoration_operator(cursor, operator_fio)
        cursor.execute(
            """
            UPDATE dbo.RestorationRequest
            SET
                DeletedAt = COALESCE(DeletedAt, SYSDATETIME()),
                DeletedBy = ?,
                DeletedByOperatorId = ?,
                DeleteReason = ?,
                Status = N'Удалено'
            WHERE RequestGuid = CONVERT(uniqueidentifier, ?)
            """,
            operator_fio or None,
            operator_id,
            reason or None,
            request_guid,
        )
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail="Запрос на восстановление не найден")
        conn.commit()
        return {"status": "deleted", "id": request_guid}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as exc:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Ошибка удаления запроса: {exc}") from exc
    finally:
        conn.close()


@app.post("/requests")
async def create_request(
    background_tasks: BackgroundTasks,
    address: str = Form(...),
    latitude: float = Form(...),
    longitude: float = Form(...),
    captured_at: Optional[str] = Form(None),
    photo: UploadFile = File(...),
):
    """
    Принимает обращение и сразу возвращает пользователю подтверждение.

    Порядок работы:
    1. Сохраняем original-файл.
    2. Создаём processed JPEG.
    3. Записываем обращение, координаты, адрес и пути к файлам в БД.
    4. Сразу возвращаем request_id пользователю.
    5. Нейросетевой анализ выполняется в фоне и позже обновляет БД.
    """
    extension = check_file_extension(photo.filename)
    request_id = generate_request_id()

    try:
        original_path = save_original_photo(photo, request_id, extension)
        processed_path = convert_to_jpeg(original_path, request_id)

        report_id = save_initial_data_to_sql_server(
            request_id=request_id,
            address=address,
            latitude=latitude,
            longitude=longitude,
            captured_at=captured_at,
            original_path=original_path,
            processed_path=processed_path,
        )

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Ошибка приёма обращения: {str(e)}")

    background_tasks.add_task(
        process_report_analysis_background,
        report_id,
        request_id,
        processed_path,
    )

    return JSONResponse(
        build_received_api_response(
            request_id=request_id,
            report_id=report_id,
            address=address,
            latitude=latitude,
            longitude=longitude,
            captured_at=captured_at,
            original_path=original_path,
            processed_path=processed_path,
        )
    )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("server:app", host="127.0.0.1", port=8765, reload=True)
