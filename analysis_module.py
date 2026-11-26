from __future__ import annotations

from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

import cv2
import numpy as np
from ultralytics import YOLO
from PIL import Image, ImageDraw, ImageFont


# ============================================================
# НАСТРОЙКИ НЕЙРОСЕТИ
# ============================================================

BASE_DIR = Path(__file__).resolve().parent

# Финальная рабочая модель.
# Если захочешь переключиться на V3, поменяй путь здесь.
MODEL_PATH = BASE_DIR / "runs" / "v3" / "weights" / "best.pt"

# Важно: модель обучалась/проверялась на 1024, поэтому серверный анализ
# тоже должен использовать 1024.
IMAGE_SIZE = 1024

# Низкий общий порог для YOLO. Дальше detections фильтруются по классам.
CONFIDENCE_THRESHOLD = 0.01

# IoU для NMS внутри YOLO.
IOU_THRESHOLD = 0.50

# Merge оставлен только как утилита, но для расчёта оценки больше не используется.
# Оценка считается по исходным отфильтрованным маскам.
MERGE_DISTANCE = 120


# ============================================================
# КЛАССЫ, ВЕСА И ЦВЕТА
# ============================================================

# min_area_critical — процент площади изображения, после которого
# конкретный класс дефекта сам по себе переводит участок в "Критическую" категорию.
# Для tile_damage используется порог 12%: он отделяет локальные повреждения
# плитки от выраженных участков разрушения покрытия.
CLASS_PRIORITY = {
    0: {"name": "crack", "ru_name": "Трещина дорожного покрытия", "weight": 2, "min_area_critical": 10.0},
    1: {"name": "hole", "ru_name": "Выбоина", "weight": 5, "min_area_critical": 3.0},
    2: {"name": "tile_damage", "ru_name": "Повреждение тротуарных плит", "weight": 3, "min_area_critical": 12.0},
    3: {"name": "weed", "ru_name": "Деформация покрытия, вызванная растительностью", "weight": 1, "min_area_critical": 20.0},
}

CLASS_COLORS = {
    0: (0, 255, 255),    # crack - жёлтый
    1: (0, 0, 255),      # hole - красный
    2: (255, 0, 255),    # tile_damage - пурпурный
    3: (0, 255, 0),      # weed - зелёный
}

CLASS_NAMES = {
    0: "crack",
    1: "hole",
    2: "tile_damage",
    3: "weed",
}

# Индивидуальные пороги уверенности.
# Эти значения подобраны под практическую демонстрацию:
# crack/hole/tile_damage оставляем достаточно "смелыми",
# weed фильтруем строже из-за частых ложных срабатываний на ветки/траву/мусор.
MIN_CONF_BY_CLASS = {
    0: 0.18,  # crack
    1: 0.20,  # hole
    2: 0.22,  # tile_damage
    3: 0.60,  # weed
}

# Минимальная площадь маски в процентах от изображения.
# Нужна, чтобы отсекать мелкие случайные срабатывания.
MIN_AREA_PERCENT_BY_CLASS = {
    0: 0.010,  # crack
    1: 0.05,   # hole
    2: 0.06,   # tile_damage
    3: 0.20,   # weed
}


# ============================================================
# ТРЁХУРОВНЕВАЯ ШКАЛА КРИТИЧНОСТИ
# ============================================================

SEVERITY_LEVELS = {
    1: "Незначительная",
    2: "Существенная",
    3: "Критическая",
}

OVERALL_SEVERITY_THRESHOLDS = {
    "minor_max": 5.0,
    "significant_max": 18.0,
}


# ============================================================
# ЗАГРУЗКА МОДЕЛИ
# ============================================================

_model: Optional[YOLO] = None


def get_model() -> YOLO:
    """
    Загружает модель один раз и дальше переиспользует её.
    Это быстрее, чем загружать модель при каждом обращении.
    """
    global _model

    if _model is None:
        if not MODEL_PATH.exists():
            raise FileNotFoundError(f"Модель не найдена: {MODEL_PATH}")
        _model = YOLO(str(MODEL_PATH))

    return _model


# ============================================================
# UNICODE-SAFE ЧТЕНИЕ / ЗАПИСЬ ИЗОБРАЖЕНИЙ
# ============================================================

def imread_unicode(path: str | Path) -> Optional[np.ndarray]:
    """
    cv2.imread на Windows иногда плохо работает с кириллицей в пути.
    Поэтому читаем файл через numpy.fromfile + cv2.imdecode.
    """
    path = Path(path)

    try:
        data = np.fromfile(str(path), dtype=np.uint8)
        if data.size == 0:
            return None
        return cv2.imdecode(data, cv2.IMREAD_COLOR)
    except Exception:
        return None


def imwrite_unicode(path: str | Path, image: np.ndarray, quality: int = 95) -> bool:
    """
    cv2.imwrite на Windows иногда плохо работает с кириллицей в пути.
    Поэтому сохраняем через cv2.imencode + tofile.
    """
    path = Path(path)

    if path.suffix.lower() == ".png":
        ext = ".png"
        params = []
    else:
        ext = ".jpg"
        params = [cv2.IMWRITE_JPEG_QUALITY, quality]

    ok, buffer = cv2.imencode(ext, image, params)
    if not ok:
        return False

    buffer.tofile(str(path))
    return True


# ============================================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ============================================================

def round2(value: float) -> float:
    """Округление до двух знаков после запятой."""
    return round(float(value), 2)


def resize_mask_to_image(mask_data: np.ndarray, image_height: int, image_width: int) -> np.ndarray:
    """
    result.masks.data обычно имеет размер inference tensor.
    Приводим маску к размеру исходного изображения.
    """
    mask = mask_data.astype(np.float32)
    mask_resized = cv2.resize(mask, (image_width, image_height), interpolation=cv2.INTER_LINEAR)
    return (mask_resized > 0.5).astype(np.uint8)


def merge_nearby_defects(
    boxes: List[List[float]],
    labels: List[int],
    scores: List[float],
    distance_threshold: int = MERGE_DISTANCE,
) -> Tuple[List[List[float]], List[int], List[float]]:
    """
    Объединяет близкие однотипные дефекты.

    Важно:
    эта функция больше не используется для расчёта итоговой площади,
    чтобы не терять площади нескольких масок при объединении.
    Её можно использовать только для дополнительной визуальной группировки.
    """
    if len(boxes) == 0:
        return [], [], []

    boxes_np = np.array(boxes)
    labels_np = np.array(labels)
    scores_np = np.array(scores)

    merged_boxes = []
    merged_labels = []
    merged_scores = []
    used = set()

    sorted_indices = np.argsort(scores_np)[::-1]

    for i in sorted_indices:
        if i in used:
            continue

        group = [i]

        for j in sorted_indices:
            if j in used or j == i:
                continue

            if labels_np[i] != labels_np[j]:
                continue

            center_i = (
                (boxes_np[i][0] + boxes_np[i][2]) / 2,
                (boxes_np[i][1] + boxes_np[i][3]) / 2,
            )
            center_j = (
                (boxes_np[j][0] + boxes_np[j][2]) / 2,
                (boxes_np[j][1] + boxes_np[j][3]) / 2,
            )

            distance = np.sqrt(
                (center_i[0] - center_j[0]) ** 2
                + (center_i[1] - center_j[1]) ** 2
            )

            if distance < distance_threshold:
                group.append(j)

        group_boxes = boxes_np[group]
        merged_box = [
            float(np.min(group_boxes[:, 0])),
            float(np.min(group_boxes[:, 1])),
            float(np.max(group_boxes[:, 2])),
            float(np.max(group_boxes[:, 3])),
        ]

        merged_boxes.append(merged_box)
        merged_labels.append(int(labels_np[i]))
        merged_scores.append(float(np.max(scores_np[group])))
        used.update(group)

    return merged_boxes, merged_labels, merged_scores


def calculate_severity_level(class_id: int, area_percent: float) -> Tuple[int, str]:
    """
    Определяет критичность отдельного дефекта по трёхуровневой шкале.

    1 — Незначительная
    2 — Существенная
    3 — Критическая
    """
    config = CLASS_PRIORITY[class_id]
    critical_area = config["min_area_critical"]

    if area_percent >= critical_area:
        return 3, SEVERITY_LEVELS[3]

    if area_percent >= critical_area / 3:
        return 2, SEVERITY_LEVELS[2]

    return 1, SEVERITY_LEVELS[1]


def calculate_severity(class_id: int, area_percent: float) -> str:
    """Совместимость со старым кодом: возвращает только текстовый уровень."""
    return calculate_severity_level(class_id, area_percent)[1]


def calculate_overall_severity(class_summary: Dict[str, Dict[str, float]]) -> Tuple[int, str, float]:
    """
    Рассчитывает общую критичность участка по трёхуровневой шкале.

    Логика комбинированная:
    1. Для каждого класса считается индивидуальный уровень по площади класса.
    2. Если хотя бы один класс достиг критического порога, итог сразу становится критическим.
    3. Если критического порога нет, считается взвешенный индекс повреждения.
    4. Итоговый уровень не может быть ниже максимального уровня среди обнаруженных классов.

    Это нужно, чтобы ситуация вида:
    crack = 7.4% при T=10%
    не превращалась в "Незначительную" только из-за малого веса класса.
    Для такого случая индивидуальная оценка crack = "Существенная",
    поэтому итоговая оценка тоже должна быть не ниже "Существенной".
    """
    weighted_damage = 0.0
    max_class_severity_level = 1

    for class_id, data in class_summary.items():
        class_id_int = int(class_id)
        area = float(data["total_area_percent"])

        if area <= 0:
            continue

        weight = CLASS_PRIORITY[class_id_int]["weight"]
        critical_area = CLASS_PRIORITY[class_id_int]["min_area_critical"]

        weighted_damage += area * weight

        class_severity_level, _ = calculate_severity_level(class_id_int, area)
        max_class_severity_level = max(max_class_severity_level, class_severity_level)

        # Прямое правило:
        # если суммарная площадь дефектов класса достигла критического порога,
        # весь участок считаем критическим.
        if area >= critical_area:
            damage_index = weighted_damage / 5.0
            return 3, SEVERITY_LEVELS[3], round2(damage_index)

    damage_index = weighted_damage / 5.0

    if damage_index < OVERALL_SEVERITY_THRESHOLDS["minor_max"]:
        index_severity_level = 1
    elif damage_index < OVERALL_SEVERITY_THRESHOLDS["significant_max"]:
        index_severity_level = 2
    else:
        index_severity_level = 3

    overall_level = max(max_class_severity_level, index_severity_level)
    return overall_level, SEVERITY_LEVELS[overall_level], round2(damage_index)


def calculate_overall_score(class_summary: Dict[str, Dict[str, float]]) -> Tuple[int, str]:
    """
    Совместимость со старым названием функции.
    Теперь возвращает уровень критичности: 1, 2 или 3.
    """
    severity_level, severity_status, _ = calculate_overall_severity(class_summary)
    return severity_level, severity_status


def generate_recommendations(class_summary: Dict[str, Dict[str, float]]) -> List[str]:
    """Формирует рекомендации на основе найденных дефектов."""
    recommendations = []

    sorted_classes = sorted(
        class_summary.items(),
        key=lambda x: CLASS_PRIORITY[int(x[0])]["weight"],
        reverse=True,
    )

    for class_id, data in sorted_classes:
        if data["count"] == 0:
            continue

        config = CLASS_PRIORITY[int(class_id)]
        name = config["ru_name"]
        area = data["total_area_percent"]

        severity_level, _ = calculate_severity_level(int(class_id), area)

        if severity_level == 3:
            recommendations.append(
                f"Критическая критичность: {name} ({area:.2f}% площади). Требуется приоритетное устранение."
            )
        elif severity_level == 2:
            recommendations.append(
                f"Существенная критичность: {name} ({area:.2f}% площади). Рекомендуется плановый ремонт."
            )
        else:
            recommendations.append(
                f"Незначительная критичность: {name} ({area:.2f}% площади). Достаточно наблюдения."
            )

    if not recommendations:
        recommendations.append("Дефекты не обнаружены")

    return recommendations


def determine_defect_type(class_summary: Dict[str, Dict[str, float]]) -> Dict[str, Any]:
    """
    Определяет преобладающий тип дефекта по площади найденных дефектов.
    """
    active_classes = []
    total_area = sum(float(data["total_area_percent"]) for data in class_summary.values())

    if total_area <= 0:
        return {
            "main_defect_type": "дефекты не обнаружены",
            "dominant_class": None,
            "dominant_share_percent": 0.0,
            "defect_type_details": [],
        }

    for class_id, data in class_summary.items():
        count = int(data["count"])
        area = float(data["total_area_percent"])

        if count <= 0 or area <= 0:
            continue

        share = (area / total_area) * 100

        active_classes.append({
            "class_id": int(class_id),
            "class": CLASS_PRIORITY[int(class_id)]["name"],
            "ru_name": CLASS_PRIORITY[int(class_id)]["ru_name"],
            "count": count,
            "area_percent": round2(area),
            "share_percent": round2(share),
        })

    active_classes.sort(key=lambda item: item["share_percent"], reverse=True)

    if not active_classes:
        return {
            "main_defect_type": "дефекты не обнаружены",
            "dominant_class": None,
            "dominant_share_percent": 0.0,
            "defect_type_details": [],
        }

    dominant = active_classes[0]

    if dominant["share_percent"] >= 70:
        return {
            "main_defect_type": dominant["ru_name"],
            "dominant_class": dominant["class"],
            "dominant_share_percent": dominant["share_percent"],
            "defect_type_details": active_classes,
        }

    significant = [item for item in active_classes if item["share_percent"] >= 15]

    if len(significant) == 1 and len(active_classes) > 1:
        significant.append(active_classes[1])

    names = [item["ru_name"] for item in significant]
    main_defect_type = " и ".join(names)

    return {
        "main_defect_type": main_defect_type,
        "dominant_class": dominant["class"],
        "dominant_share_percent": dominant["share_percent"],
        "defect_type_details": active_classes,
    }


def compact_class_summary(class_summary: Dict[str, Dict[str, float]]) -> Dict[str, Any]:
    """Делает понятную сводку по классам."""
    result = {}

    for class_id, data in class_summary.items():
        info = CLASS_PRIORITY[int(class_id)]
        result[info["name"]] = {
            "ru_name": info["ru_name"],
            "count": int(data["count"]),
            "total_area_percent": round2(data["total_area_percent"]),
            "critical_area_percent": round2(info["min_area_critical"]),
            "max_confidence": round2(data["max_confidence"]),
        }

    return result


# ============================================================
# РУССКИЙ ТЕКСТ НА ИЗОБРАЖЕНИИ
# ============================================================

def get_cyrillic_font(size: int = 24) -> ImageFont.FreeTypeFont:
    """
    Возвращает шрифт с поддержкой кириллицы.
    Нужен, потому что cv2.putText не умеет нормально рисовать русский текст.
    """
    possible_fonts = [
        "C:/Windows/Fonts/arial.ttf",
        "C:/Windows/Fonts/calibri.ttf",
        "C:/Windows/Fonts/tahoma.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]

    for font_path in possible_fonts:
        if Path(font_path).exists():
            return ImageFont.truetype(font_path, size=size)

    return ImageFont.load_default()


def draw_cyrillic_label(
    img: np.ndarray,
    text: str,
    x: int,
    y: int,
    font_size: int = 24,
    padding: int = 6,
) -> np.ndarray:
    """
    Рисует русскую подпись на изображении через PIL.
    Возвращает изображение обратно в формате OpenCV (BGR).
    """
    rgb_img = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
    pil_img = Image.fromarray(rgb_img)
    draw = ImageDraw.Draw(pil_img)
    font = get_cyrillic_font(font_size)

    bbox = draw.textbbox((0, 0), text, font=font)
    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]

    if y - text_h - padding * 2 >= 0:
        bg_x1 = x
        bg_y1 = y - text_h - padding * 2
        bg_x2 = x + text_w + padding * 2
        bg_y2 = y
        text_x = x + padding
        text_y = y - text_h - padding
    else:
        bg_x1 = x
        bg_y1 = y
        bg_x2 = x + text_w + padding * 2
        bg_y2 = y + text_h + padding * 2
        text_x = x + padding
        text_y = y + padding

    img_w = img.shape[1]

    if bg_x2 > img_w:
        shift = bg_x2 - img_w
        bg_x1 -= shift
        bg_x2 -= shift
        text_x -= shift

    bg_x1 = max(0, bg_x1)
    text_x = max(padding, text_x)

    draw.rectangle(
        [bg_x1, bg_y1, bg_x2, bg_y2],
        fill=(0, 0, 0)
    )
    draw.text(
        (text_x, text_y),
        text,
        font=font,
        fill=(255, 255, 255)
    )

    return cv2.cvtColor(np.array(pil_img), cv2.COLOR_RGB2BGR)


# ============================================================
# ГЛАВНАЯ ФУНКЦИЯ ДЛЯ СЕРВЕРА
# ============================================================

def analyze_image(processed_photo_path: str | Path, request_id: str, result_dir: str | Path) -> Dict[str, Any]:
    """
    Анализирует одно изображение.

    На выход возвращает только полезные для сервера данные:
    - фото с разметкой;
    - уровень критичности;
    - общий процент дефектов;
    - преобладающий тип дефекта;
    - список детекций;
    - сводку по классам;
    - рекомендации.

    Важно:
    расчёт площади и критичности теперь выполняется по исходным отфильтрованным маскам,
    а не по объединённым bbox. Это делает итоговую оценку стабильнее.
    """
    processed_photo_path = Path(processed_photo_path)
    result_dir = Path(result_dir)
    result_dir.mkdir(parents=True, exist_ok=True)

    result_photo_path = result_dir / f"{request_id}_result.jpg"

    img = imread_unicode(processed_photo_path)

    if img is None:
        raise ValueError(f"Не удалось прочитать изображение: {processed_photo_path}")

    image_height, image_width = img.shape[:2]
    image_area_px = image_height * image_width

    model = get_model()

    results = model.predict(
        source=str(processed_photo_path),
        save=False,
        conf=CONFIDENCE_THRESHOLD,
        imgsz=IMAGE_SIZE,
        iou=IOU_THRESHOLD,
        verbose=False,
    )

    visual_img = img.copy()
    overlay = img.copy()
    combined_mask = np.zeros((image_height, image_width), dtype=np.uint8)

    detections = []

    class_summary = {
        str(i): {"count": 0, "total_area_percent": 0.0, "max_confidence": 0.0}
        for i in range(4)
    }

    # Для итоговой площади по каждому классу используем объединение масок,
    # а не сумму площадей отдельных детекций. Это важно для трещин:
    # несколько bbox/масок могут пересекаться, и простое суммирование
    # завышает площадь класса, из-за чего участок может ошибочно стать
    # "Критическим".
    class_masks = {
        str(i): np.zeros((image_height, image_width), dtype=np.uint8)
        for i in range(4)
    }

    for result in results:
        boxes = result.boxes
        masks = result.masks

        if boxes is None or len(boxes) == 0:
            continue

        for i, box in enumerate(boxes):
            label = int(box.cls[0])
            score = float(box.conf[0])

            if label not in CLASS_NAMES:
                continue

            if score < MIN_CONF_BY_CLASS[label]:
                continue

            x1, y1, x2, y2 = map(int, box.xyxy[0].cpu().numpy().tolist())

            x1 = max(0, min(x1, image_width - 1))
            x2 = max(0, min(x2, image_width - 1))
            y1 = max(0, min(y1, image_height - 1))
            y2 = max(0, min(y2, image_height - 1))

            mask_binary = None

            if masks is not None and masks.data is not None and i < len(masks.data):
                mask_data = masks.data[i].detach().cpu().numpy()
                mask_binary = resize_mask_to_image(mask_data, image_height, image_width)
            else:
                # Резервный вариант для ситуации, если маска отсутствует:
                # используем bbox как грубую область. Для YOLOv8-seg обычно
                # должны использоваться именно маски.
                mask_binary = np.zeros((image_height, image_width), dtype=np.uint8)
                mask_binary[y1:y2, x1:x2] = 1

            mask_area_px = int(mask_binary.sum())
            mask_area_percent = (mask_area_px / image_area_px) * 100 if image_area_px > 0 else 0.0

            if mask_area_percent < MIN_AREA_PERCENT_BY_CLASS[label]:
                continue

            color = CLASS_COLORS.get(label, (0, 255, 255))

            class_key = str(label)
            combined_mask = np.maximum(combined_mask, mask_binary)
            class_masks[class_key] = np.maximum(class_masks[class_key], mask_binary)

            color_layer = np.zeros_like(overlay)
            color_layer[:, :] = color
            overlay = np.where(mask_binary[:, :, None].astype(bool), color_layer, overlay)

            severity_level, severity = calculate_severity_level(label, mask_area_percent)

            detections.append({
                "class": CLASS_NAMES.get(label, "unknown"),
                "ru_class": CLASS_PRIORITY[label]["ru_name"],
                "confidence": round2(score),
                "bbox": [x1, y1, x2, y2],
                "mask_area_percent": round2(mask_area_percent),
                "severity_level": severity_level,
                "severity": severity,
            })

            class_summary[class_key]["count"] += 1
            class_summary[class_key]["max_confidence"] = max(
                class_summary[class_key]["max_confidence"],
                float(score),
            )

            cv2.rectangle(visual_img, (x1, y1), (x2, y2), color, 4)

            label_text = f"{CLASS_PRIORITY[label]['ru_name']}: {score:.2%}, {severity}"

            visual_img = draw_cyrillic_label(
                img=visual_img,
                text=label_text,
                x=x1,
                y=y1,
                font_size=24,
                padding=6,
            )

    if detections:
        cv2.addWeighted(overlay, 0.4, visual_img, 0.6, 0, visual_img)

    unique_defect_pixels = int(combined_mask.sum())
    total_defect_area_percent = (unique_defect_pixels / image_area_px) * 100 if image_area_px > 0 else 0.0
    total_defect_area_percent = min(total_defect_area_percent, 100.0)

    # Итоговая площадь класса считается по объединённой маске класса.
    # Так один и тот же пиксель не учитывается несколько раз при пересечении
    # нескольких детекций одного класса.
    for class_id in class_summary:
        class_area_px = int(class_masks[class_id].sum())
        class_area_percent = (class_area_px / image_area_px) * 100 if image_area_px > 0 else 0.0
        class_summary[class_id]["total_area_percent"] = round2(class_area_percent)
        class_summary[class_id]["max_confidence"] = round2(class_summary[class_id]["max_confidence"])

    overall_score, overall_status, damage_index = calculate_overall_severity(class_summary)
    recommendations = generate_recommendations(class_summary)
    defect_type = determine_defect_type(class_summary)

    defect_counts = {
        CLASS_PRIORITY[int(class_id)]["name"]: int(data["count"])
        for class_id, data in class_summary.items()
    }

    ok = imwrite_unicode(result_photo_path, visual_img, quality=95)
    if not ok:
        raise ValueError(f"Не удалось сохранить результат: {result_photo_path}")

    if not detections:
        return {
            "result_photo_path": str(result_photo_path),
            "main_defect_type": defect_type["main_defect_type"],
            "dominant_class": defect_type["dominant_class"],
            "dominant_share_percent": defect_type["dominant_share_percent"],
            "overall_score": 1,
            "overall_status": "Незначительная",
            "severity_level": 1,
            "severity_status": "Незначительная",
            "damage_index": 0.0,
            "total_defect_area_percent": 0.0,
            "detections": [],
            "defect_counts": defect_counts,
            "class_summary": compact_class_summary(class_summary),
            "recommendations": ["Дефекты не обнаружены"],
        }

    return {
        "result_photo_path": str(result_photo_path),

        "main_defect_type": defect_type["main_defect_type"],
        "dominant_class": defect_type["dominant_class"],
        "dominant_share_percent": defect_type["dominant_share_percent"],
        "defect_type_details": defect_type["defect_type_details"],

        "overall_score": overall_score,
        "overall_status": overall_status,
        "severity_level": overall_score,
        "severity_status": overall_status,
        "damage_index": damage_index,
        "total_defect_area_percent": round2(total_defect_area_percent),

        "defect_counts": defect_counts,
        "class_summary": compact_class_summary(class_summary),
        "detections": detections,
        "recommendations": recommendations,
    }
