"""
SystemWatch GPU modülü.

Her ekran kartını ayrı ayrı izler. Kaynaklar (backend):
  - Windows : PDH performans sayaçları (tüm üreticiler, Görev Yöneticisi ile aynı kaynak)
              + DXGI (kart adları, VRAM) + NVML (varsa, sadece NVIDIA sıcaklığı için)
  - Linux   : NVML (NVIDIA) + sysfs gpu_busy_percent (AMD)
              Intel (i915/xe) listelenir ama kullanımı okunamaz (PMU root yetkisi ister)
  - macOS   : desteklenmiyor

Tk'ye bağımlı değildir; ek bağımlılık gerektirmez (NVML için nvidia-ml-py opsiyoneldir).
"""

import ctypes
import json
import logging
import math
import platform
import re
import shlex
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("systemwatch")

OS_NAME = platform.system()  # "Windows", "Linux", "Darwin" (macOS)
GIB = 1024 ** 3


# ---------------------------------------------------------------------------
# Hata tipleri ve yardımcılar
# ---------------------------------------------------------------------------

class SystemWatchError(Exception):
    """SystemWatch'a özgü tüm hataların temel sınıfı."""


class MetricUnavailableError(SystemWatchError):
    """Bir metrik (disk, GPU, ...) bu sistemde okunamadığında fırlatılır."""

    def __init__(self, metric, reason):
        self.metric = metric
        self.reason = reason
        super().__init__(f"{metric}: {reason}")


class GpuBackendUnavailable(SystemWatchError):
    """Bir GPU kaynağı (NVML, PDH, sysfs) bu sistemde başlatılamadı."""


def _try(func, default=None):
    """Opsiyonel donanım bilgilerini okurken tek bir alan yüzünden her şeyi kaybetmemek için."""

    try:
        return func()
    except Exception:
        return default


def _text(value):
    return value.decode() if isinstance(value, bytes) else value


# ---------------------------------------------------------------------------
# Veri tipleri
# ---------------------------------------------------------------------------

@dataclass
class GpuDevice:
    id: str                       # yeniden başlatmalar arasında sabit kimlik (ayar + CSV için)
    model: str                    # ham model adı
    vendor: str = "-"
    source: str | None = None     # "NVML" / "PDH" / "sysfs"; None = izlenemiyor
    reason: str | None = None     # izlenemiyorsa sebebi
    vram_total: int | None = None
    label: str = ""               # görünen ad (aynı modelden iki kart varsa "#2" eklenir)

    @property
    def monitored(self):
        return self.source is not None


@dataclass
class GpuReading:
    usage: float | None = None    # %
    vram_used: int | None = None  # bayt
    vram_total: int | None = None
    temp: float | None = None     # °C
    error: str | None = None

    @property
    def vram_percent(self):
        if self.vram_used is None or not self.vram_total:
            return None
        return self.vram_used / self.vram_total * 100


class GpuBackend:
    """Bir GPU kaynağı. devices başlatılırken doldurulur, read() her saniye çağrılır."""

    source = ""

    def __init__(self):
        self.devices = []

    def read(self):
        """{device.id: GpuReading}. Kaynak tamamen bozulursa MetricUnavailableError."""
        raise NotImplementedError

    def close(self):
        pass


# ---------------------------------------------------------------------------
# NVIDIA: NVML (Windows + Linux)
# ---------------------------------------------------------------------------

class NvmlBackend(GpuBackend):
    source = "NVML"

    def __init__(self):
        super().__init__()

        try:
            import pynvml
        except ImportError as error:
            raise GpuBackendUnavailable("nvidia-ml-py kurulu değil") from error

        try:
            pynvml.nvmlInit()
        except Exception as error:
            raise GpuBackendUnavailable(f"NVML başlatılamadı ({error})") from error

        self.nv = pynvml
        self._closed = False
        self._handles = {}

        try:
            for index in range(pynvml.nvmlDeviceGetCount()):
                handle = pynvml.nvmlDeviceGetHandleByIndex(index)
                bus = _try(lambda: _text(pynvml.nvmlDeviceGetPciInfo(handle).busId), f"index{index}")
                memory = _try(lambda: pynvml.nvmlDeviceGetMemoryInfo(handle))

                device = GpuDevice(
                    id=f"nvml:{bus.lower()}",
                    model=_try(lambda: _text(pynvml.nvmlDeviceGetName(handle)), "NVIDIA GPU"),
                    vendor="NVIDIA",
                    source=self.source,
                    vram_total=memory.total if memory else None,
                )
                self.devices.append(device)
                self._handles[device.id] = handle
        except Exception as error:
            self.close()
            raise GpuBackendUnavailable(f"NVIDIA kartları listelenemedi ({error})") from error

        if not self.devices:
            self.close()
            raise GpuBackendUnavailable("NVIDIA GPU bulunamadı")

    def read(self):
        nv = self.nv
        readings = {}

        for device_id, handle in self._handles.items():
            try:
                usage = float(nv.nvmlDeviceGetUtilizationRates(handle).gpu)
            except nv.NVMLError as error:
                readings[device_id] = GpuReading(error=str(error))
                continue

            memory = _try(lambda: nv.nvmlDeviceGetMemoryInfo(handle))
            temp = _try(lambda: nv.nvmlDeviceGetTemperature(handle, nv.NVML_TEMPERATURE_GPU))

            readings[device_id] = GpuReading(
                usage=usage,
                vram_used=memory.used if memory else None,
                vram_total=memory.total if memory else None,
                temp=temp,
            )

        return readings

    def specs(self):
        """Ayrıntılı NVIDIA kart bilgileri (Settings sayfası ve PDF için)."""

        nv = self.nv
        driver = _try(lambda: _text(nv.nvmlSystemGetDriverVersion()), "-")
        cuda = _try(lambda: nv.nvmlSystemGetCudaDriverVersion())
        cuda = f"{cuda // 1000}.{cuda % 1000 // 10}" if cuda else "-"

        specs = []

        for device in self.devices:
            handle = self._handles[device.id]
            gpu_clock = _try(lambda: nv.nvmlDeviceGetMaxClockInfo(handle, nv.NVML_CLOCK_GRAPHICS))
            mem_clock = _try(lambda: nv.nvmlDeviceGetMaxClockInfo(handle, nv.NVML_CLOCK_MEM))
            power = _try(lambda: nv.nvmlDeviceGetPowerManagementLimit(handle))
            temp = _try(lambda: nv.nvmlDeviceGetTemperature(handle, nv.NVML_TEMPERATURE_GPU))
            pcie_gen = _try(lambda: nv.nvmlDeviceGetMaxPcieLinkGeneration(handle))
            pcie_width = _try(lambda: nv.nvmlDeviceGetMaxPcieLinkWidth(handle))

            specs.append({
                "Model": device.model,
                "Üretici": "NVIDIA",
                "VRAM": f"{device.vram_total / GIB:.1f} GB" if device.vram_total else "-",
                "Sürücü": driver,
                "CUDA": cuda,
                "Maks. GPU saati": f"{gpu_clock} MHz" if gpu_clock else "-",
                "Maks. bellek saati": f"{mem_clock} MHz" if mem_clock else "-",
                "Güç limiti": f"{power / 1000:.0f} W" if power else "-",
                "PCIe": f"Gen {pcie_gen} x{pcie_width}" if pcie_gen else "-",
                "Sıcaklık (şu an)": f"{temp} °C" if temp is not None else "-",
            })

        return specs

    def close(self):
        if not self._closed:
            self._closed = True
            _try(self.nv.nvmlShutdown)


# ---------------------------------------------------------------------------
# Linux: sysfs (AMD ve gpu_busy_percent sunan diğer sürücüler)
# ---------------------------------------------------------------------------

@dataclass
class DrmCard:
    name: str      # card0
    device: Path   # /sys/class/drm/card0/device
    slot: str      # PCI adresi, ör. 0000:03:00.0
    driver: str
    vendor: str
    model: str

    @property
    def id(self):
        return f"drm:{self.slot or self.name}"


def scan_drm_cards():
    """/sys/class/drm altındaki ekran kartları (bağlantı noktaları hariç), numara sırasıyla."""

    cards = []
    root = Path("/sys/class/drm")

    entries = [path for path in root.glob("card*") if re.fullmatch(r"card\d+", path.name)]

    for card in sorted(entries, key=lambda path: int(path.name[4:])):
        device = card / "device"
        driver = _try(lambda: (device / "driver").resolve().name, "-")
        slot = _try(lambda: device.resolve().name, "")
        vendor, model = "-", f"{driver} ({card.name})"

        if slot:
            output = _try(lambda: subprocess.run(
                ["lspci", "-mm", "-s", slot], capture_output=True, text=True, timeout=5
            ).stdout.strip())

            fields = _try(lambda: shlex.split(output), []) if output else []
            if len(fields) >= 4:
                vendor, model = fields[2], fields[3]

        cards.append(DrmCard(card.name, device, slot, driver, vendor, model))

    return cards


def _read_int(path):
    return int(Path(path).read_text().strip())


def _hwmon_temp(device):
    for path in sorted(device.glob("hwmon/hwmon*/temp1_input")):
        value = _try(lambda: _read_int(path))
        if value is not None:
            return value / 1000
    return None


class SysfsBackend(GpuBackend):
    source = "sysfs"

    def __init__(self, cards):
        super().__init__()
        self._cards = {}

        for card in cards:
            if not (card.device / "gpu_busy_percent").exists():
                continue

            device = GpuDevice(
                id=card.id,
                model=card.model,
                vendor=card.vendor,
                source=self.source,
                vram_total=_try(lambda: _read_int(card.device / "mem_info_vram_total")),
            )
            self.devices.append(device)
            self._cards[device.id] = card

        if not self.devices:
            raise GpuBackendUnavailable("gpu_busy_percent sunan kart yok")

    @property
    def covered_ids(self):
        return set(self._cards)

    def read(self):
        readings = {}

        for device_id, card in self._cards.items():
            try:
                usage = float(_read_int(card.device / "gpu_busy_percent"))
            except (OSError, ValueError) as error:
                readings[device_id] = GpuReading(error=f"sysfs okunamadı ({error})")
                continue

            readings[device_id] = GpuReading(
                usage=usage,
                vram_used=_try(lambda: _read_int(card.device / "mem_info_vram_used")),
                vram_total=_try(lambda: _read_int(card.device / "mem_info_vram_total")),
                temp=_hwmon_temp(card.device),
            )

        return readings


def _unsupported_reason(card, nvml_error):
    if card.driver == "nvidia":
        return f"NVIDIA izlenemiyor: {nvml_error or 'NVML yok'}"
    if card.driver in ("i915", "xe"):
        return "Intel GPU kullanımı okunamıyor (i915/xe PMU root yetkisi ister)"
    return f"'{card.driver}' sürücüsü kullanım bilgisi sunmuyor"


# ---------------------------------------------------------------------------
# Windows: PDH sayaçlarını gruplama (saf fonksiyonlar, her platformda test edilebilir)
# ---------------------------------------------------------------------------

# Örnek instance: pid_1234_luid_0x00000000_0x0000D1E5_phys_0_eng_3_engtype_VideoDecode
_ENGINE_RE = re.compile(r"luid_0x([0-9a-f]+)_0x([0-9a-f]+)_phys_(\d+)_eng_(\d+)", re.IGNORECASE)
_LUID_RE = re.compile(r"luid_0x([0-9a-f]+)_0x([0-9a-f]+)", re.IGNORECASE)


def parse_luid(instance):
    """Instance adından (high, low) LUID çifti; bulunamazsa None."""

    match = _LUID_RE.search(instance)
    return (int(match[1], 16), int(match[2], 16)) if match else None


def aggregate_engine_usage(items):
    """
    Görev Yöneticisi'nin yöntemi: her motorun (eng_N) tüm süreçlerdeki kullanımı toplanır,
    GPU kullanımı = en meşgul motorun değeri. Hepsini toplamak %100'ü aşar.
    items: [(instance_adı, değer)] -> {luid: yüzde}
    """

    per_engine = {}

    for name, value in items:
        match = _ENGINE_RE.search(name)

        if not match or value is None or not math.isfinite(value):
            continue

        key = ((int(match[1], 16), int(match[2], 16)), int(match[3]), int(match[4]))
        per_engine[key] = per_engine.get(key, 0.0) + value

    usage = {}

    for (luid, _, _), total in per_engine.items():
        usage[luid] = max(usage.get(luid, 0.0), min(total, 100.0))

    return usage


def sum_by_luid(items):
    """GPU Adapter Memory gibi adaptör başına sayaçlar: {luid: toplam}."""

    totals = {}

    for name, value in items:
        luid = parse_luid(name)

        if luid is None or value is None or not math.isfinite(value):
            continue

        totals[luid] = totals.get(luid, 0.0) + value

    return totals


# ---------------------------------------------------------------------------
# Windows: DXGI ve PDH (ctypes)
# ---------------------------------------------------------------------------

_VENDORS = {0x10DE: "NVIDIA", 0x1002: "AMD", 0x1022: "AMD", 0x8086: "Intel", 0x5143: "Qualcomm"}
_MICROSOFT_VENDOR = 0x1414          # Basic Render Driver, Remote Display vb. sanal adaptörler
_DXGI_ADAPTER_FLAG_SOFTWARE = 2
_DXGI_ERROR_NOT_FOUND = 0x887A0002
_IID_IDXGIFactory1 = "770aae78-f26f-4dba-a829-253c83d1b387"

# COM vtable sıraları (IUnknown: 0-2, IDXGIObject: 3-6)
_RELEASE = 2
_FACTORY1_ENUM_ADAPTERS1 = 12
_ADAPTER1_GET_DESC1 = 10


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)]


class _LUID(ctypes.Structure):
    _fields_ = [("LowPart", ctypes.c_uint32), ("HighPart", ctypes.c_int32)]


class _DXGI_ADAPTER_DESC1(ctypes.Structure):
    _fields_ = [
        ("Description", ctypes.c_wchar * 128),
        ("VendorId", ctypes.c_uint),
        ("DeviceId", ctypes.c_uint),
        ("SubSysId", ctypes.c_uint),
        ("Revision", ctypes.c_uint),
        ("DedicatedVideoMemory", ctypes.c_size_t),
        ("DedicatedSystemMemory", ctypes.c_size_t),
        ("SharedSystemMemory", ctypes.c_size_t),
        ("AdapterLuid", _LUID),
        ("Flags", ctypes.c_uint),
    ]


def _guid(text):
    value = uuid.UUID(text)
    return _GUID(value.fields[0], value.fields[1], value.fields[2],
                 (ctypes.c_ubyte * 8)(*value.bytes[8:]))


def _com_call(obj, index, *args, argtypes=()):
    """COM nesnesinin vtable'ındaki index numaralı metodu çağırır; HRESULT döner."""

    vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    prototype = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)
    return prototype(vtable[index])(obj, *args)


def enumerate_dxgi_adapters():
    """Fiziksel ekran kartları: ad, üretici, LUID ve gerçek VRAM (4 GB sınırı yok)."""

    dxgi = ctypes.WinDLL("dxgi")
    dxgi.CreateDXGIFactory1.argtypes = [ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
    dxgi.CreateDXGIFactory1.restype = ctypes.c_long

    factory = ctypes.c_void_p()
    iid = _guid(_IID_IDXGIFactory1)
    hr = dxgi.CreateDXGIFactory1(ctypes.byref(iid), ctypes.byref(factory))

    if hr < 0:
        raise GpuBackendUnavailable(f"DXGI başlatılamadı (0x{hr & 0xFFFFFFFF:08X})")

    adapters = []

    try:
        index = 0

        while True:
            adapter = ctypes.c_void_p()
            hr = _com_call(factory, _FACTORY1_ENUM_ADAPTERS1, index, ctypes.byref(adapter),
                           argtypes=(ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)))

            if hr & 0xFFFFFFFF == _DXGI_ERROR_NOT_FOUND:
                break
            if hr < 0:
                raise GpuBackendUnavailable(f"DXGI adaptörleri listelenemedi (0x{hr & 0xFFFFFFFF:08X})")

            try:
                desc = _DXGI_ADAPTER_DESC1()
                hr = _com_call(adapter, _ADAPTER1_GET_DESC1, ctypes.byref(desc),
                               argtypes=(ctypes.POINTER(_DXGI_ADAPTER_DESC1),))

                if (hr >= 0 and not desc.Flags & _DXGI_ADAPTER_FLAG_SOFTWARE
                        and desc.VendorId != _MICROSOFT_VENDOR):
                    adapters.append({
                        "name": desc.Description.strip() or "GPU",
                        "vendor_id": desc.VendorId,
                        "device_id": desc.DeviceId,
                        "subsys_id": desc.SubSysId,
                        "dedicated": desc.DedicatedVideoMemory,
                        "shared": desc.SharedSystemMemory,
                        "luid": (desc.AdapterLuid.HighPart & 0xFFFFFFFF, desc.AdapterLuid.LowPart),
                    })
            finally:
                _com_call(adapter, _RELEASE)

            index += 1
    finally:
        _com_call(factory, _RELEASE)

    return adapters


_PDH_FMT_DOUBLE = 0x00000200
_PDH_FMT_NOCAP100 = 0x00008000
_PDH_MORE_DATA = 0x800007D2
# Henüz/artık instance yoksa ya da ilk örnekse dönen kodlar: hata değil, "veri yok"
_PDH_EMPTY = {0x800007D1, 0x800007D5, 0xC0000BC6}
_PDH_VALID = (0, 1)  # PDH_CSTATUS_VALID_DATA, PDH_CSTATUS_NEW_DATA


class _PDH_FMT_COUNTERVALUE(ctypes.Structure):
    # C'de CStatus + 8 baytlık union; double hizalaması sayesinde ofset 8 olur
    _fields_ = [("CStatus", ctypes.c_uint32), ("doubleValue", ctypes.c_double)]


class _PDH_FMT_COUNTERVALUE_ITEM_W(ctypes.Structure):
    _fields_ = [("szName", ctypes.c_wchar_p), ("FmtValue", _PDH_FMT_COUNTERVALUE)]


class _PdhQuery:
    """Joker karakterli (*) PDH sayaçları; instance'lar her toplamada yeniden genişletilir."""

    def __init__(self, required, optional=()):
        pdh = ctypes.WinDLL("pdh")
        handle = ctypes.c_void_p

        pdh.PdhOpenQueryW.argtypes = [ctypes.c_wchar_p, ctypes.c_size_t, ctypes.POINTER(handle)]
        pdh.PdhAddEnglishCounterW.argtypes = [handle, ctypes.c_wchar_p, ctypes.c_size_t,
                                              ctypes.POINTER(handle)]
        pdh.PdhCollectQueryData.argtypes = [handle]
        pdh.PdhGetFormattedCounterArrayW.argtypes = [
            handle, ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
        pdh.PdhCloseQuery.argtypes = [handle]

        for function in (pdh.PdhOpenQueryW, pdh.PdhAddEnglishCounterW, pdh.PdhCollectQueryData,
                         pdh.PdhGetFormattedCounterArrayW, pdh.PdhCloseQuery):
            function.restype = ctypes.c_uint32

        self.pdh = pdh
        self.query = handle()
        self.counters = {}

        status = pdh.PdhOpenQueryW(None, 0, ctypes.byref(self.query))
        if status:
            raise GpuBackendUnavailable(f"PDH sorgusu açılamadı (0x{status:08X})")

        # Türkçe Windows'ta sayaç adları yerelleştirilmiş: İngilizce adla eklemek şart
        for path in list(required) + list(optional):
            counter = handle()
            status = pdh.PdhAddEnglishCounterW(self.query, path, 0, ctypes.byref(counter))

            if status == 0:
                self.counters[path] = counter
            elif path in required:
                self.close()
                raise GpuBackendUnavailable(
                    f"'{path}' sayacı yok (Windows 10 1709 veya üstü gerekir, 0x{status:08X})")
            else:
                log.info("Opsiyonel PDH sayacı eklenemedi: %s (0x%08X)", path, status)

    def collect(self):
        status = self.pdh.PdhCollectQueryData(self.query)
        if status:
            raise MetricUnavailableError("GPU", f"PDH verisi toplanamadı (0x{status:08X})")

    def values(self, path):
        """[(instance_adı, değer)]. Sayaç eklenmemişse ya da veri yoksa boş liste."""

        counter = self.counters.get(path)
        if counter is None:
            return []

        function = self.pdh.PdhGetFormattedCounterArrayW
        fmt = _PDH_FMT_DOUBLE | _PDH_FMT_NOCAP100

        # İki çağrı arasında yeni süreç (instance) eklenirse boyut büyür: birkaç kez dene
        for _ in range(3):
            size, count = ctypes.c_uint32(0), ctypes.c_uint32(0)
            status = function(counter, fmt, ctypes.byref(size), ctypes.byref(count), None)

            if status in _PDH_EMPTY or (status == 0 and size.value == 0):
                return []
            if status != _PDH_MORE_DATA:
                raise MetricUnavailableError("GPU", f"PDH sayacı okunamadı (0x{status:08X})")

            buffer = ctypes.create_string_buffer(size.value)
            status = function(counter, fmt, ctypes.byref(size), ctypes.byref(count), buffer)

            if status == _PDH_MORE_DATA:
                continue
            if status in _PDH_EMPTY:
                return []
            if status:
                raise MetricUnavailableError("GPU", f"PDH sayacı okunamadı (0x{status:08X})")

            items = ctypes.cast(buffer, ctypes.POINTER(_PDH_FMT_COUNTERVALUE_ITEM_W * count.value)).contents
            # szName işaretçileri buffer'ın içini gösteriyor: buffer yaşarken kopyala
            return [(item.szName or "", item.FmtValue.doubleValue)
                    for item in items if item.FmtValue.CStatus in _PDH_VALID]

        return []

    def close(self):
        if self.query:
            self.pdh.PdhCloseQuery(self.query)
            self.query = ctypes.c_void_p()


class WindowsPdhBackend(GpuBackend):
    """
    Tüm üreticiler için kullanım + bellek. NVIDIA kartların sıcaklığı, model adı
    tek eşleşiyorsa NVML'den alınır (aynı modelden iki kart varsa yanlış karta
    yazmamak için sıcaklık gösterilmez).
    """

    source = "PDH"
    ENGINE = r"\GPU Engine(*)\Utilization Percentage"
    DEDICATED = r"\GPU Adapter Memory(*)\Dedicated Usage"
    SHARED = r"\GPU Adapter Memory(*)\Shared Usage"
    INTEGRATED_LIMIT = 512 * 1024 ** 2   # bundan az ayrılmış VRAM'i olan kart tümleşik sayılır
    SLOW_READ_SECONDS = 0.05

    def __init__(self, nvml=None):
        super().__init__()

        adapters = enumerate_dxgi_adapters()
        if not adapters:
            raise GpuBackendUnavailable("DXGI fiziksel ekran kartı bulamadı")

        self._pdh = _PdhQuery([self.ENGINE], [self.DEDICATED, self.SHARED])

        try:
            self._pdh.collect()  # oran sayaçları ilk örnekte geçersizdir: referans örnek
        except MetricUnavailableError as error:
            self._pdh.close()
            raise GpuBackendUnavailable(error.reason) from error

        self._adapters = {}
        seen = {}

        for adapter in adapters:
            base = (f"pci:{adapter['vendor_id']:04x}:{adapter['device_id']:04x}:"
                    f"{adapter['subsys_id']:08x}")
            seen[base] = seen.get(base, 0) + 1
            integrated = adapter["dedicated"] < self.INTEGRATED_LIMIT

            device = GpuDevice(
                id=base if seen[base] == 1 else f"{base}#{seen[base]}",
                model=adapter["name"],
                vendor=_VENDORS.get(adapter["vendor_id"], f"0x{adapter['vendor_id']:04X}"),
                source=self.source,
                vram_total=adapter["shared"] if integrated else adapter["dedicated"],
            )
            adapter["integrated"] = integrated
            self.devices.append(device)
            self._adapters[device.id] = adapter

        self.nvml = nvml
        self._nvml_map = self._match_nvml(nvml) if nvml else {}
        self._slow_warned = False

    def _match_nvml(self, nvml):
        """DXGI kartı -> NVML kartı, sadece model adı iki tarafta da tek ise."""

        def unique(devices):
            counts = {}
            for device in devices:
                counts[device.model] = counts.get(device.model, 0) + 1
            return {device.model: device.id for device in devices if counts[device.model] == 1}

        ours, theirs = unique(self.devices), unique(nvml.devices)
        return {ours[model]: theirs[model] for model in ours.keys() & theirs.keys()}

    def read(self):
        started = time.perf_counter()

        self._pdh.collect()
        usage = aggregate_engine_usage(self._pdh.values(self.ENGINE))
        dedicated = sum_by_luid(self._pdh.values(self.DEDICATED))
        shared = sum_by_luid(self._pdh.values(self.SHARED))
        has_memory = self.DEDICATED in self._pdh.counters

        nvml_readings = {}
        if self._nvml_map:
            try:
                nvml_readings = self.nvml.read()
            except Exception as error:
                log.debug("NVML sıcaklığı okunamadı: %s", error)

        elapsed = time.perf_counter() - started
        if elapsed > self.SLOW_READ_SECONDS and not self._slow_warned:
            self._slow_warned = True
            log.warning("GPU sayaçlarını okumak yavaş: %.0f ms (arayüz takılabilir)", elapsed * 1000)

        readings = {}

        for device in self.devices:
            adapter = self._adapters[device.id]
            luid = adapter["luid"]
            memory = shared if adapter["integrated"] else dedicated
            nvml_reading = nvml_readings.get(self._nvml_map.get(device.id))

            readings[device.id] = GpuReading(
                # Hiçbir süreç bu kartı kullanmıyorsa instance da yoktur: %0
                usage=usage.get(luid, 0.0),
                vram_used=int(memory.get(luid, 0)) if has_memory else None,
                vram_total=device.vram_total,
                temp=nvml_reading.temp if nvml_reading else None,
            )

        return readings

    def close(self):
        self._pdh.close()
        if self.nvml:
            self.nvml.close()


# ---------------------------------------------------------------------------
# Tüm kaynakları birleştiren izleyici
# ---------------------------------------------------------------------------

def _open_backend(factory):
    """(backend, None) ya da başlatılamazsa (None, sebep)."""

    try:
        return factory(), None
    except GpuBackendUnavailable as error:
        return None, str(error)
    except Exception as error:  # ctypes/DLL hataları vb.: GPU yüzünden uygulama açılmamazlık etmesin
        log.exception("GPU kaynağı başlatılırken beklenmeyen hata")
        return None, f"{type(error).__name__}: {error}"


def _default_backends():
    """(backends, izlenemeyen_kartlar, hiç GPU yoksa sebep)"""

    if OS_NAME == "Windows":
        nvml, _ = _open_backend(NvmlBackend)
        pdh, error = _open_backend(lambda: WindowsPdhBackend(nvml))

        if pdh:
            return [pdh], [], None

        log.info("Windows GPU sayaçları kullanılamıyor: %s", error)

        if nvml:
            return [nvml], [], None

        return [], [], f"Windows GPU sayaçları okunamadı ({error})"

    if OS_NAME == "Linux":
        nvml, nvml_error = _open_backend(NvmlBackend)
        cards = _try(scan_drm_cards, [])

        if nvml:
            cards = [card for card in cards if card.driver != "nvidia"]

        sysfs, _ = _open_backend(lambda: SysfsBackend(cards))
        covered = sysfs.covered_ids if sysfs else set()

        extra = [
            GpuDevice(id=card.id, model=card.model, vendor=card.vendor,
                      reason=_unsupported_reason(card, nvml_error))
            for card in cards if card.id not in covered
        ]

        backends = [backend for backend in (nvml, sysfs) if backend]
        reason = extra[0].reason if extra else "NVIDIA/AMD GPU bulunamadı"
        return backends, extra, reason

    if OS_NAME == "Darwin":
        return [], [], "macOS'ta GPU kullanımı yetkisiz okunamıyor"

    return [], [], "Bu işletim sisteminde GPU izleme desteklenmiyor"


def _assign_labels(devices):
    counts, seen = {}, {}

    for device in devices:
        counts[device.model] = counts.get(device.model, 0) + 1

    for device in devices:
        seen[device.model] = seen.get(device.model, 0) + 1
        device.label = device.model if counts[device.model] == 1 else f"{device.model} #{seen[device.model]}"


class GpuMonitor:
    """Tüm GPU kaynaklarını tek noktadan yönetir; bir kaynak bozulursa diğerleri çalışır."""

    def __init__(self, backends=None, extra_devices=(), reason=None):
        if backends is None:
            backends, extra_devices, reason = _default_backends()

        self.backends = list(backends)
        self.devices = [device for backend in self.backends for device in backend.devices]
        self.devices += list(extra_devices)
        self.reason = reason or "Desteklenen GPU bulunamadı"

        _assign_labels(self.devices)

        self.nvml = next((backend for backend in self.backends if isinstance(backend, NvmlBackend)),
                         None)
        if self.nvml is None:
            self.nvml = next((backend.nvml for backend in self.backends
                              if isinstance(backend, WindowsPdhBackend) and backend.nvml), None)

        for device in self.devices:
            if device.monitored:
                log.info("GPU algılandı: %s (%s)", device.label, device.source)
            else:
                log.info("GPU izlenemiyor: %s (%s)", device.label, device.reason)

        if not self.devices:
            log.info("GPU izlenemiyor: %s", self.reason)

    @property
    def available(self):
        return any(device.monitored for device in self.devices)

    @property
    def monitored(self):
        return [device for device in self.devices if device.monitored]

    def device(self, device_id):
        return next((device for device in self.devices if device.id == device_id), None)

    def read_all(self):
        """({device.id: GpuReading}, [hata mesajları]). Asla istisna fırlatmaz."""

        readings = {}

        for backend in self.backends:
            try:
                result = backend.read()
            except MetricUnavailableError as error:
                result, message = {}, error.reason
            except Exception as error:
                result, message = {}, f"beklenmeyen hata ({type(error).__name__}: {error})"
            else:
                message = "okunamadı"

            for device in backend.devices:
                readings[device.id] = result.get(device.id) or GpuReading(error=message)

        errors = [f"GPU ({self.device(device_id).label}): {reading.error}"
                  for device_id, reading in readings.items() if reading.error]

        return readings, errors

    def close(self):
        for backend in self.backends:
            _try(backend.close)


# ---------------------------------------------------------------------------
# Spesifikasyonlar (Settings sayfası, PDF)
# ---------------------------------------------------------------------------

def collect_gpu_specs(gpu):
    """
    Tüm ekran kartlarının bilgilerini toplar (yavaş olabilir, arka planda çağrılmalı).
      Windows: NVML + Win32_VideoController (VRAM, DXGI'dan düzeltilir)
      Linux:   NVML + sysfs/lspci
    """

    specs = gpu.nvml.specs() if gpu.nvml else []
    known = {spec["Model"] for spec in specs}

    if OS_NAME == "Windows":
        specs += [spec for spec in _windows_gpu_specs(gpu) if spec["Model"] not in known]
    elif OS_NAME == "Linux":
        specs += _linux_gpu_specs(skip_nvidia=bool(known))
    else:
        specs.append({"Model": "-", "Not": "Bu işletim sisteminde GPU bilgisi desteklenmiyor"})

    status = {}
    for device in gpu.devices:
        status[device.model] = (f"Destekleniyor ({device.source})" if device.monitored
                                else f"Desteklenmiyor: {device.reason}")

    for spec in specs:
        if spec["Model"] != "-":
            spec["Kullanım izleme"] = status.get(spec["Model"], "Desteklenmiyor")

    return specs


def _windows_gpu_specs(gpu):
    command = (
        "Get-CimInstance Win32_VideoController | Select-Object Name,AdapterCompatibility,"
        "AdapterRAM,DriverVersion,VideoProcessor,CurrentHorizontalResolution,"
        "CurrentVerticalResolution,CurrentRefreshRate | ConvertTo-Json -Compress"
    )

    result = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True, text=True, timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    if result.returncode != 0 or not result.stdout.strip():
        raise SystemWatchError(f"Win32_VideoController okunamadı: {result.stderr.strip()[:200]}")

    items = json.loads(result.stdout)
    items = items if isinstance(items, list) else [items]

    # DXGI'nın verdiği gerçek VRAM (AdapterRAM 32 bit: 4 GB'ta kesilir)
    dxgi_vram = {device.model: device.vram_total for device in gpu.devices
                 if device.source == "PDH" and device.vram_total}

    specs = []

    for item in items:
        name = item.get("Name") or "-"
        ram = item.get("AdapterRAM")

        if name in dxgi_vram:
            vram = f"{dxgi_vram[name] / GIB:.1f} GB"
        elif not ram:
            vram = "-"
        elif ram >= 4 * GIB - 1024 ** 2:
            vram = "≥ 4 GB (Windows bu alanda daha fazlasını gösteremiyor)"
        else:
            vram = f"{ram / GIB:.1f} GB"

        width = item.get("CurrentHorizontalResolution")
        height = item.get("CurrentVerticalResolution")
        refresh = item.get("CurrentRefreshRate")

        specs.append({
            "Model": name,
            "Üretici": item.get("AdapterCompatibility") or "-",
            "İşlemci": item.get("VideoProcessor") or "-",
            "VRAM": vram,
            "Sürücü": item.get("DriverVersion") or "-",
            "Çözünürlük": f"{width} x {height}" if width else "-",
            "Yenileme hızı": f"{refresh} Hz" if refresh else "-",
        })

    return specs


def _linux_gpu_specs(skip_nvidia):
    specs = []

    for card in scan_drm_cards():
        if skip_nvidia and card.driver == "nvidia":
            continue

        vram = _try(lambda: _read_int(card.device / "mem_info_vram_total"))

        specs.append({
            "Model": card.model,
            "Üretici": card.vendor,
            "VRAM": f"{vram / GIB:.1f} GB" if vram else "Paylaşımlı / bilinmiyor",
            "Sürücü": card.driver,
            "PCI adresi": card.slot or "-",
        })

    return specs
