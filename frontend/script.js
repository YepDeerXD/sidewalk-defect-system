// YANDEX-GEOCODER-SAFE-V1: Яндекс Геокодер через server.py, защита от устаревших async-ответов.

const API_URL = "/requests";

const form = document.getElementById("reportForm");
const formScreen = document.getElementById("formScreen");
const thanksScreen = document.getElementById("thanksScreen");
const thanksRequestId = document.getElementById("thanksRequestId");
const newReportButton = document.getElementById("newReportButton");

const dropZone = document.getElementById("dropZone");
const photoInput = document.getElementById("photoInput");
const fileName = document.getElementById("fileName");
const exifStatus = document.getElementById("exifStatus");
const addressInput = document.getElementById("addressInput");
const dateInput = document.getElementById("dateInput");
const latitudeInput = document.getElementById("latitudeInput");
const longitudeInput = document.getElementById("longitudeInput");
const submitButton = document.getElementById("submitButton");
const resultBox = document.getElementById("resultBox");
const mapStatus = document.getElementById("mapStatus");
const findAddressButton = document.getElementById("findAddressButton");
const geocodeAddressButton = document.getElementById("geocodeAddressButton");
const clearLocationButton = document.getElementById("clearLocationButton");
const mapContainer = document.getElementById("mapContainer");

let map = null;
let marker = null;

// Счётчик защищает форму от гонок async-запросов.
// Например: пользователь быстро кликает несколько точек на карте,
// а старый reverse-geocode приходит позже и перезаписывает адрес.
let locationRequestVersion = 0;

function nextLocationRequestVersion() {
    locationRequestVersion += 1;
    return locationRequestVersion;
}

function isCurrentLocationRequest(version) {
    return version === locationRequestVersion;
}

const DEFAULT_LOCATION = {
    latitude: 54.7104,
    longitude: 20.4522,
    zoom: 12
};

// lon_min, lat_max, lon_max, lat_min
const KALININGRAD_VIEWBOX = "20.30,54.82,20.75,54.58";

setDefaultDate();
initMap();

newReportButton.addEventListener("click", () => {
    resetFormState();
    thanksScreen.classList.add("hidden");
    formScreen.classList.remove("hidden");
    window.scrollTo({ top: 0, behavior: "smooth" });
});

dropZone.addEventListener("click", () => photoInput.click());

dropZone.addEventListener("dragover", (event) => {
    event.preventDefault();
    dropZone.classList.add("dragover");
});

dropZone.addEventListener("dragleave", () => {
    dropZone.classList.remove("dragover");
});

dropZone.addEventListener("drop", (event) => {
    event.preventDefault();
    dropZone.classList.remove("dragover");

    const file = event.dataTransfer.files[0];
    if (file) {
        photoInput.files = event.dataTransfer.files;
        handleSelectedFile(file);
    }
});

photoInput.addEventListener("change", () => {
    const file = photoInput.files[0];
    if (file) {
        handleSelectedFile(file);
    }
});

addressInput.addEventListener("input", () => {
    addressInput.classList.remove("input-error");
    nextLocationRequestVersion();

    if (!latitudeInput.dataset.fromExif && !latitudeInput.dataset.fromMap) {
        latitudeInput.value = "";
        longitudeInput.value = "";
    }
});

addressInput.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") {
        return;
    }

    event.preventDefault();

    if (geocodeAddressButton) {
        geocodeAddressButton.click();
    }
});

findAddressButton.addEventListener("click", () => {
    showMap();
    mapStatus.textContent = "Карта открыта. Нажмите на карту, чтобы указать место дефекта.";
    setTimeout(() => map && map.invalidateSize(), 100);
});


async function handleAddressSearchButtonClick() {
    showMap();

    const requestVersion = nextLocationRequestVersion();
    const address = addressInput.value.trim();

    if (!address) {
        addressInput.classList.add("input-error");
        const message = "Введите адрес или поставьте точку на карте вручную.";
        mapStatus.textContent = message;
        exifStatus.textContent = message;
        setTimeout(() => map && map.invalidateSize(), 100);
        return;
    }

    addressInput.classList.remove("input-error");

    geocodeAddressButton.disabled = true;
    geocodeAddressButton.textContent = "Ищем...";

    mapStatus.textContent = "Определяем координаты по указанному адресу...";
    exifStatus.textContent = "Определяем координаты по указанному адресу...";

    let coords = null;

    try {
        coords = await geocodeAddress(address);

        if (!isCurrentLocationRequest(requestVersion)) {
            return;
        }

        if (!coords) {
            const message = "Не удалось определить координаты по указанному адресу. Поставьте точку на карте вручную.";
            mapStatus.textContent = message;
            exifStatus.textContent = message;
            showMessage("error", message);
            setTimeout(() => map && map.invalidateSize(), 100);
            return;
        }

        setCoordinates(coords.latitude, coords.longitude, "address");
        setMarker(coords.latitude, coords.longitude, 17);

        // Важно: не перезаписываем введённый пользователем адрес ответом геокодера.
        // В БД уйдёт именно текст из поля адреса + актуальные координаты.
        const message = coords.needsManualCheck
            ? "Адрес найден неточно. Проверьте точку на карте или поставьте её вручную."
            : "Адрес найден, точка поставлена на карту.";

        mapStatus.textContent = message;
        exifStatus.textContent = message;
    } catch (error) {
        if (!isCurrentLocationRequest(requestVersion)) {
            return;
        }

        console.warn("Ошибка геокодирования", error);
        const message = "Не удалось определить координаты по указанному адресу. Поставьте точку на карте вручную.";
        mapStatus.textContent = message;
        exifStatus.textContent = message;
        showMessage("error", message);
    } finally {
        if (isCurrentLocationRequest(requestVersion)) {
            geocodeAddressButton.disabled = false;
            geocodeAddressButton.textContent = "Найти адрес";
        }
    }
}

if (geocodeAddressButton) {
    geocodeAddressButton.addEventListener("click", handleAddressSearchButtonClick);
}

clearLocationButton.addEventListener("click", () => {
    latitudeInput.value = "";
    longitudeInput.value = "";
    delete latitudeInput.dataset.fromExif;
    delete latitudeInput.dataset.fromMap;

    if (marker) {
        marker.remove();
        marker = null;
    }

    if (map) {
        map.setView([DEFAULT_LOCATION.latitude, DEFAULT_LOCATION.longitude], DEFAULT_LOCATION.zoom);
    }

    mapStatus.textContent = "Точка сброшена. Нажмите «Выбрать точку на карте», чтобы открыть карту.";
});

form.addEventListener("submit", async (event) => {
    event.preventDefault();

    clearValidationErrors();

    const file = photoInput.files[0];

    if (!file) {
        dropZone.classList.add("error");
        showMessage("error", "Вы не прикрепили фото.");
        return;
    }

    if (!addressInput.value.trim()) {
        addressInput.classList.add("input-error");
        showMessage("error", "Адрес не указан.");
        return;
    }

    submitButton.disabled = true;
    showMessage("loading", "Сохраняем обращение. Пожалуйста, подождите...");

    try {
        await ensureCoordinates();

        const finalAddress = normalizeAddressForStorage(
            addressInput.value.trim(),
            getCurrentDistrictForStorage()
        );
        addressInput.value = finalAddress;

        const formData = new FormData();
        formData.append("address", finalAddress);
        formData.append("latitude", latitudeInput.value);
        formData.append("longitude", longitudeInput.value);
        formData.append("captured_at", dateInput.value || "");
        formData.append("photo", file);

        const response = await fetch(API_URL, {
            method: "POST",
            body: formData,
        });

        if (!response.ok) {
            const errorData = await safeJson(response);
            throw new Error(errorData?.detail || "Сервер вернул ошибку.");
        }

        const data = await response.json();

        thanksRequestId.textContent = data.request_id;
        formScreen.classList.add("hidden");
        thanksScreen.classList.remove("hidden");
        window.scrollTo({ top: 0, behavior: "smooth" });

    } catch (error) {
        const message = error.message || "Попробуйте позже.";

        const isGeocodingProblem =
            message.includes("Не удалось точно определить дом") ||
            message.includes("Поставьте точку на карте") ||
            message.includes("Не удалось определить координаты");

        if (isGeocodingProblem) {
            showMessage("error", message);
        } else {
            showMessage(
                "error",
                `Возникли технические неполадки. ${message}`
            );
        }
    } finally {
        submitButton.disabled = false;
    }
});

function resetFormState() {
    form.reset();
    clearValidationErrors();

    fileName.textContent = "";
    latitudeInput.value = "";
    longitudeInput.value = "";
    delete latitudeInput.dataset.fromExif;
    delete latitudeInput.dataset.fromMap;

    resultBox.className = "result hidden";
    resultBox.innerHTML = "";

    if (marker) {
        marker.remove();
        marker = null;
    }

    hideMap();
    setDefaultDate();
    exifStatus.textContent = "После выбора фото сайт попробует определить координаты из геометки.";
}

function clearValidationErrors() {
    dropZone.classList.remove("error");
    addressInput.classList.remove("input-error");
}

function showMap() {
    mapContainer.classList.remove("hidden");
    mapStatus.textContent = "Нажмите на карту, чтобы указать место дефекта.";

    if (map) {
        setTimeout(() => map.invalidateSize(), 100);
    }
}

function hideMap() {
    mapContainer.classList.add("hidden");
    mapStatus.textContent = "Карта скрыта. Нажмите «Выбрать точку на карте», чтобы выбрать точку вручную.";

    if (map) {
        map.setView([DEFAULT_LOCATION.latitude, DEFAULT_LOCATION.longitude], DEFAULT_LOCATION.zoom);
    }
}

function initMap() {
    if (typeof L === "undefined") {
        mapStatus.textContent = "Не удалось загрузить карту. Проверьте подключение к интернету.";
        return;
    }

    map = L.map("map").setView([DEFAULT_LOCATION.latitude, DEFAULT_LOCATION.longitude], DEFAULT_LOCATION.zoom);

    L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
        maxZoom: 19,
        attribution: "&copy; OpenStreetMap"
    }).addTo(map);

    map.on("click", async (event) => {
        const requestVersion = nextLocationRequestVersion();
        const { lat, lng } = event.latlng;

        setCoordinates(lat, lng, "map");
        setMarker(lat, lng, map.getZoom());

        mapStatus.textContent = "Получаем адрес выбранной точки...";

        const address = await reverseGeocode(lat, lng);

        if (!isCurrentLocationRequest(requestVersion)) {
            return;
        }

        if (address) {
            addressInput.value = address;
            addressInput.classList.remove("input-error");
            mapStatus.textContent = "Точка выбрана, адрес заполнен автоматически.";
        } else {
            mapStatus.textContent = "Точка выбрана. Адрес не найден, можно ввести его вручную.";
        }
    });
}

function setMarker(latitude, longitude, zoom = 16) {
    if (!map) return;

    showMap();

    if (marker) {
        marker.setLatLng([latitude, longitude]);
    } else {
        marker = L.marker([latitude, longitude], { draggable: true }).addTo(map);

        marker.on("dragend", async () => {
            const requestVersion = nextLocationRequestVersion();
            const position = marker.getLatLng();

            setCoordinates(position.lat, position.lng, "map");

            mapStatus.textContent = "Получаем адрес выбранной точки...";

            const address = await reverseGeocode(position.lat, position.lng);

            if (!isCurrentLocationRequest(requestVersion)) {
                return;
            }

            if (address) {
                addressInput.value = address;
                addressInput.classList.remove("input-error");
                mapStatus.textContent = "Точка перемещена, адрес обновлён.";
            } else {
                mapStatus.textContent = "Точка перемещена. Адрес не найден, можно ввести его вручную.";
            }
        });
    }

    map.setView([latitude, longitude], zoom);
    setTimeout(() => map.invalidateSize(), 100);
}

function setCoordinates(latitude, longitude, source) {
    latitudeInput.value = latitude;
    longitudeInput.value = longitude;

    delete latitudeInput.dataset.fromExif;
    delete latitudeInput.dataset.fromMap;

    if (source === "exif") latitudeInput.dataset.fromExif = "true";
    if (source === "map") latitudeInput.dataset.fromMap = "true";
}

async function handleSelectedFile(file) {
    clearValidationErrors();

    const requestVersion = nextLocationRequestVersion();

    fileName.textContent = file.name;
    latitudeInput.value = "";
    longitudeInput.value = "";
    delete latitudeInput.dataset.fromExif;
    delete latitudeInput.dataset.fromMap;

    exifStatus.textContent = "Пробуем определить координаты из фотографии...";

    try {
        const gps = await exifr.gps(file);
        const exif = await exifr.parse(file, ["DateTimeOriginal"]);

        if (!isCurrentLocationRequest(requestVersion)) {
            return;
        }

        if (exif?.DateTimeOriginal) {
            const date = new Date(exif.DateTimeOriginal);
            if (!isNaN(date.getTime())) {
                dateInput.value = date.toISOString().slice(0, 10);
            }
        }

        if (gps && gps.latitude && gps.longitude) {
            setCoordinates(gps.latitude, gps.longitude, "exif");
            setMarker(gps.latitude, gps.longitude, 17);

            exifStatus.textContent = "Координаты найдены в геометке фотографии.";
            mapStatus.textContent = "Точка установлена по геометке фотографии.";

            const address = await reverseGeocode(gps.latitude, gps.longitude);

            if (!isCurrentLocationRequest(requestVersion)) {
                return;
            }

            if (address) {
                addressInput.value = address;
                addressInput.classList.remove("input-error");
            }
        } else {
            exifStatus.textContent = "Геометка в фото не найдена. Введите адрес вручную или откройте карту.";
        }
    } catch {
        if (isCurrentLocationRequest(requestVersion)) {
            exifStatus.textContent = "Не удалось прочитать геометку. Введите адрес вручную или откройте карту.";
        }
    }
}

async function ensureCoordinates() {
    if (latitudeInput.value && longitudeInput.value) return;

    const address = addressInput.value.trim();

    if (!address) {
        throw new Error("Адрес не указан.");
    }

    const requestVersion = nextLocationRequestVersion();

    exifStatus.textContent = "Определяем координаты по указанному адресу...";
    mapStatus.textContent = "Определяем координаты по указанному адресу...";

    let coords = null;

    try {
        coords = await geocodeAddress(address);
    } catch (error) {
        console.warn("Ошибка геокодирования", error);
        coords = null;
    }

    if (!isCurrentLocationRequest(requestVersion)) {
        throw new Error("Местоположение было изменено во время поиска. Повторите отправку.");
    }

    if (!coords) {
        const message = "Не удалось определить координаты по указанному адресу. Поставьте точку на карте вручную.";
        showMap();
        exifStatus.textContent = message;
        mapStatus.textContent = message;
        throw new Error(message);
    }

    setCoordinates(coords.latitude, coords.longitude, "address");
    setMarker(coords.latitude, coords.longitude, 17);

    exifStatus.textContent = coords.needsManualCheck
        ? "Адрес найден неточно. Проверьте точку на карте или поставьте её вручную."
        : "Адрес найден, точка поставлена на карту.";
    mapStatus.textContent = exifStatus.textContent;
}

function normalizeAddress(address) {
    return address
        .trim()
        .replace(/\s+/g, " ")
        .replace(/,/g, ", ")
        .replace(/\s+,/g, ",")
        .replace(/,+/g, ",")
        .replace(/\bкалиниград\b/gi, "Калининград")
        .replace(/\bдом\b/gi, "")
        .replace(/\bд\.\s*/gi, "")
        .replace(/\s+/g, " ")
        .trim();
}

function extractHouseNumber(address) {
    const normalized = normalizeAddress(address);
    const match = normalized.match(/(?:^|[,\s])(?:д\.?\s*)?(\d+[а-яА-Яa-zA-Z]?(?:\/\d+)?)(?:$|[,\s])/);
    return match ? match[1].toLowerCase() : "";
}

function extractStreetName(address) {
    let normalized = normalizeAddress(address)
        .replace(/\b(Россия|Калининград)\b/gi, " ")
        .replace(/\b(дом|д\.)\b/gi, " ")
        .replace(/\d+[а-яА-Яa-zA-Z]?(?:\/\d+)?/g, " ")
        .replace(/,/g, " ")
        .replace(/\s+/g, " ")
        .trim();

    return normalized;
}

function cleanStreetForSearch(street) {
    return street
        .replace(/\bпроспект\b/gi, "проспект")
        .replace(/\bпр-т\b/gi, "проспект")
        .replace(/\bул\.?\b/gi, "улица")
        .replace(/\s+/g, " ")
        .trim();
}

function capitalizeWords(text) {
    return String(text || "")
        .toLowerCase()
        .split(" ")
        .filter(Boolean)
        .map(word => word.charAt(0).toUpperCase() + word.slice(1))
        .join(" ");
}

function capitalizeAddressName(text) {
    const lowercaseWords = new Set(["парк", "сквер", "пруд", "озеро"]);
    const words = String(text || "").toLowerCase().split(" ").filter(Boolean);

    return words
        .map((word, index) => {
            if (index > 0 && lowercaseWords.has(word)) {
                return word;
            }
            return word.charAt(0).toUpperCase() + word.slice(1);
        })
        .join(" ");
}

function splitAddressTokens(text) {
    return String(text || "")
        .toLowerCase()
        .replace(/ё/g, "е")
        .replace(/[.,;:()]/g, " ")
        .replace(/\s+/g, " ")
        .trim()
        .split(" ")
        .filter(Boolean);
}

function detectDistrictFromText(text) {
    const raw = String(text || "").toLowerCase();

    if (raw.includes("московск")) {
        return "Московский район";
    }

    if (raw.includes("ленинградск")) {
        return "Ленинградский район";
    }

    if (raw.includes("центральн")) {
        return "Центральный район";
    }

    return "";
}

function detectDistrictFromCoordinates(latitude, longitude) {
    const lat = Number(latitude);
    const lon = Number(longitude);

    if (Number.isNaN(lat) || Number.isNaN(lon)) {
        return "";
    }

    // Приближённое резервное определение района Калининграда.
    // Сначала используем данные OSM/Nominatim, а эта логика нужна только если район не пришёл.
    if (lat < 54.705) {
        return "Московский район";
    }

    if (lon > 20.535 || lat > 54.735) {
        return "Ленинградский район";
    }

    return "Центральный район";
}

function getCurrentDistrictForStorage() {
    const fromAddress = detectDistrictFromText(addressInput.value);

    if (fromAddress) {
        return fromAddress;
    }

    if (latitudeInput.value && longitudeInput.value) {
        return detectDistrictFromCoordinates(latitudeInput.value, longitudeInput.value);
    }

    return "";
}

function getDistrictFromNominatimResult(result) {
    const address = result?.address || {};
    const candidates = [
        address.city_district,
        address.district,
        address.borough,
        address.suburb,
        address.neighbourhood,
        result?.display_name
    ];

    for (const candidate of candidates) {
        const district = detectDistrictFromText(candidate || "");
        if (district) {
            return district;
        }
    }

    return detectDistrictFromCoordinates(result?.lat, result?.lon);
}

function detectStreetType(tokens) {
    if (tokens.includes("проспект") || tokens.includes("пр-т") || tokens.includes("пр")) {
        return "проспект";
    }

    if (tokens.includes("переулок") || tokens.includes("пер")) {
        return "переулок";
    }

    if (tokens.includes("бульвар") || tokens.includes("бул")) {
        return "бульвар";
    }

    if (tokens.includes("шоссе")) {
        return "шоссе";
    }

    if (tokens.includes("площадь") || tokens.includes("пл")) {
        return "площадь";
    }

    if (tokens.includes("набережная") || tokens.includes("наб")) {
        return "набережная";
    }

    return "улица";
}

function looksLikeNamedPlace(tokens, house) {
    if (house) {
        return false;
    }

    const placeWords = new Set([
        "парк", "сквер", "пруд", "озеро", "остров", "аллея", "сад"
    ]);

    return tokens.some(token => placeWords.has(token));
}

function normalizeAddressForStorage(originalAddress, districtOverride = "") {
    const raw = String(originalAddress || "").trim();
    const house = extractHouseNumber(raw);

    const serviceWords = new Set([
        "россия", "рф",
        "калининград",
        "город", "г",
        "городской", "округ",
        "район",
        "центральный", "ленинградский", "московский",
        "улица", "ул",
        "проспект", "пр-т", "пр",
        "переулок", "пер",
        "бульвар", "бул",
        "шоссе",
        "площадь", "пл",
        "набережная", "наб",
        "дом", "д"
    ]);

    const tokens = splitAddressTokens(raw);
    const district = districtOverride || detectDistrictFromText(raw) || getCurrentDistrictForStorage() || "район не определён";
    const streetType = detectStreetType(tokens);

    const streetTokens = tokens.filter(token => {
        if (serviceWords.has(token)) {
            return false;
        }

        // Убираем номер дома: 37, 37а, 37/2
        if (/^\d+[a-zа-я]?(\/\d+)?$/i.test(token)) {
            return false;
        }

        return true;
    });

    const nameRaw = streetTokens.join(" ");

    if (!nameRaw) {
        return `Калининград, ${district}`;
    }

    if (looksLikeNamedPlace(streetTokens, house)) {
        return `Калининград, ${district}, ${capitalizeAddressName(nameRaw)}`;
    }

    const streetName = capitalizeWords(nameRaw);

    if (streetName && house) {
        return `Калининград, ${district}, ${streetType} ${streetName}, ${house}`;
    }

    if (streetName) {
        return `Калининград, ${district}, ${streetType} ${streetName}`;
    }

    return `Калининград, ${district}`;
}

function makeShortUserAddress(originalAddress, districtOverride = "") {
    return normalizeAddressForStorage(originalAddress, districtOverride);
}

function sameHouseNumber(found, wanted) {
    if (!wanted) return true;
    if (!found) return false;

    const f = String(found).toLowerCase().replace(/\s+/g, "");
    const w = String(wanted).toLowerCase().replace(/\s+/g, "");

    return f === w;
}

function streetMatches(result, originalAddress) {
    const addr = result.address || {};
    const road = [
        addr.road,
        addr.pedestrian,
        addr.footway,
        addr.path,
        addr.residential,
        addr.cycleway
    ].filter(Boolean).join(" ").toLowerCase();

    const street = cleanStreetForSearch(extractStreetName(originalAddress)).toLowerCase();
    const streetWords = street
        .replace(/\b(улица|проспект|переулок|бульвар|шоссе|площадь|набережная)\b/g, " ")
        .split(" ")
        .map(x => x.trim())
        .filter(Boolean);

    if (streetWords.length === 0) return false;

    return streetWords.every(word => road.includes(word) || (result.display_name || "").toLowerCase().includes(word));
}

async function geocodeAddress(address) {
    const normalized = normalizeAddress(address);

    if (!normalized) {
        return null;
    }

    const response = await fetch(`/api/geocode?address=${encodeURIComponent(normalized)}`);

    if (!response.ok) {
        return null;
    }

    const data = await response.json();

    if (!data || !data.ok || typeof data.lat !== "number" || typeof data.lng !== "number") {
        return null;
    }

    return {
        latitude: data.lat,
        longitude: data.lng,
        displayName: data.address || null,
        shortAddress: null,
        needsManualCheck: Boolean(data.needs_manual_check)
    };
}


async function findNearbyNamedPlace(latitude, longitude) {
    // Nominatim reverse иногда возвращает ближайшую улицу, даже если точка внутри парка.
    // Поэтому отдельно спрашиваем Overpass: есть ли рядом именованный парк/сквер/сад/пруд/озеро.
    const lat = Number(latitude);
    const lon = Number(longitude);

    if (Number.isNaN(lat) || Number.isNaN(lon)) {
        return "";
    }

    const query = `
        [out:json][timeout:8];
        (
          way(around:120,${lat},${lon})["name"]["leisure"~"park|garden|recreation_ground"];
          relation(around:120,${lat},${lon})["name"]["leisure"~"park|garden|recreation_ground"];
          way(around:120,${lat},${lon})["name"]["landuse"="recreation_ground"];
          relation(around:120,${lat},${lon})["name"]["landuse"="recreation_ground"];
          way(around:120,${lat},${lon})["name"]["natural"~"water|wood"];
          relation(around:120,${lat},${lon})["name"]["natural"~"water|wood"];
          way(around:120,${lat},${lon})["name"]["water"];
          relation(around:120,${lat},${lon})["name"]["water"];
        );
        out center tags 20;
    `;

    try {
        const response = await fetch("https://overpass-api.de/api/interpreter", {
            method: "POST",
            headers: {
                "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"
            },
            body: new URLSearchParams({ data: query })
        });

        if (!response.ok) {
            return "";
        }

        const data = await response.json();

        if (!data.elements || data.elements.length === 0) {
            return "";
        }

        const candidates = data.elements
            .map(element => {
                const tags = element.tags || {};
                const name = String(tags.name || "").trim();

                if (!name) {
                    return null;
                }

                let priority = 0;

                if (/южный парк/i.test(name)) priority += 100;
                if (/парк/i.test(name)) priority += 80;
                if (/сквер/i.test(name)) priority += 70;
                if (/сад/i.test(name)) priority += 60;
                if (/пруд|озеро/i.test(name)) priority += 50;

                const centerLat = Number(element.lat || element.center?.lat);
                const centerLon = Number(element.lon || element.center?.lon);

                let distance = 999999;
                if (!Number.isNaN(centerLat) && !Number.isNaN(centerLon)) {
                    distance = Math.sqrt(
                        Math.pow((centerLat - lat) * 111000, 2) +
                        Math.pow((centerLon - lon) * 65000, 2)
                    );
                }

                return { name, priority, distance };
            })
            .filter(Boolean)
            .sort((a, b) => {
                if (b.priority !== a.priority) {
                    return b.priority - a.priority;
                }
                return a.distance - b.distance;
            });

        return candidates[0]?.name || "";
    } catch {
        return "";
    }
}

async function reverseGeocode(latitude, longitude) {
    const response = await fetch(
        `/api/reverse-geocode?lat=${encodeURIComponent(latitude)}&lng=${encodeURIComponent(longitude)}`
    );

    if (!response.ok) {
        return null;
    }

    const data = await response.json();

    if (!data || !data.ok || !data.address) {
        return null;
    }

    return data.address;
}

function extractPlaceNameFromNominatimResult(nominatimResult) {
    const address = nominatimResult.address || {};
    const displayName = String(nominatimResult.display_name || "");
    const displayLower = displayName.toLowerCase();

    // Nominatim часто кладёт парк/сквер только в display_name,
    // а не в addressdetails. Поэтому сначала проверяем известные места.
    const knownPlaces = [
        "Южный парк",
        "Центральный парк",
        "Парк Победы",
        "Парк Юность",
        "Верхнее озеро",
        "Нижнее озеро",
        "Пруд Поплавок",
        "Остров Канта"
    ];

    for (const place of knownPlaces) {
        if (displayLower.includes(place.toLowerCase())) {
            return place;
        }
    }

    const candidates = [
        address.park,
        address.leisure,
        address.tourism,
        address.attraction,
        address.amenity,
        address.natural,
        address.recreation_ground,
        address.public_building,
        nominatimResult.name
    ];

    for (const candidate of candidates) {
        if (!candidate) {
            continue;
        }

        const value = String(candidate).trim();

        if (!value) {
            continue;
        }

        // Не считаем дорогу/район полноценным объектом места.
        if (/улица|проспект|переулок|бульвар|шоссе|район/i.test(value)) {
            continue;
        }

        return value;
    }

    // Запасной вариант: если в display_name есть фрагмент вида "... парк ...",
    // вытаскиваем первое похожее название.
    const parts = displayName.split(",").map(part => part.trim()).filter(Boolean);
    for (const part of parts) {
        if (/парк|сквер|озеро|пруд|остров/i.test(part) && !/улица|проспект|шоссе/i.test(part)) {
            return part;
        }
    }

    return "";
}

function makeShortAddressFromReverse(nominatimResult) {
    const address = nominatimResult.address || {};
    const district = getDistrictFromNominatimResult(nominatimResult);

    const placeName = extractPlaceNameFromNominatimResult(nominatimResult);

    const road =
        address.road ||
        address.pedestrian ||
        address.footway ||
        address.path ||
        address.cycleway ||
        address.residential ||
        "";

    const houseNumber = address.house_number || "";

    // Если точка находится внутри парка/сквера/другого объекта,
    // для обращений по тротуару полезнее сохранить понятное место, а не ближайшую улицу.
    // Поэтому место имеет приоритет над road.
    if (placeName) {
        return normalizeAddressForStorage(
            `Калининград, ${district}, ${placeName}`,
            district
        );
    }

    if (road && houseNumber) {
        return normalizeAddressForStorage(
            `Калининград, ${district}, ${road}, ${houseNumber}`,
            district
        );
    }

    if (road) {
        return normalizeAddressForStorage(
            `Калининград, ${district}, ${road}`,
            district
        );
    }

    return `Калининград, ${district || "район не определён"}`;
}

function setDefaultDate() {
    const today = new Date();
    dateInput.value = today.toISOString().slice(0, 10);
}

function showMessage(type, message) {
    resultBox.className = `result ${type}`;
    resultBox.innerHTML = message;
}

async function safeJson(response) {
    try {
        return await response.json();
    } catch {
        return null;
    }
}
