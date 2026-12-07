"""
SystemWatch analiz modülü.

Görevleri:
  - Metrikleri günlük CSV dosyalarına kaydetmek (MetricRecorder)
  - Geçmiş veriyi pandas ile analiz etmek (load_metrics, summarize, timeline)
  - CSV özet ve PDF rapor üretmek (export_summary_csv, generate_pdf_report)
  - Ayarları okumak/yazmak (load_settings, save_settings)

Tk'ye bağımlı değildir. Arayüzden çağrılır, ama tek başına da çalışır:
    python analytics.py summary --range 24h
    python analytics.py report  --range 7d
    python analytics.py list
"""

import argparse
import csv
import datetime as dt
import io
import json
import math
import os
import platform
import sys
from pathlib import Path

import pandas as pd
from matplotlib.backends.backend_pdf import PdfPages
from matplotlib.dates import DateFormatter
from matplotlib.figure import Figure


# ---------------------------------------------------------------------------
# Hatalar
# ---------------------------------------------------------------------------

class AnalyticsError(Exception):
    """Analiz/rapor tarafındaki tüm hataların temel sınıfı."""


class NoDataError(AnalyticsError):
    """Seçilen aralıkta analiz edilecek kayıt yok."""


# ---------------------------------------------------------------------------
# Klasörler ve sabitler
# ---------------------------------------------------------------------------

def _default_data_dir():
    """Kullanıcıya ait, yazılabilir veri klasörü (Windows öncelikli)."""

    override = os.environ.get("SYSTEMWATCH_DATA_DIR")
    if override:
        return Path(override)

    system = platform.system()

    if system == "Windows":
        base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
        return Path(base) / "SystemWatch"

    if system == "Darwin":
        return Path.home() / "Library" / "Application Support" / "SystemWatch"

    base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(base) / "systemwatch"


DATA_DIR = _default_data_dir()
METRICS_DIR = DATA_DIR / "metrics"
REPORTS_DIR = DATA_DIR / "reports"
SETTINGS_FILE = DATA_DIR / "settings.json"

METRICS = ["cpu", "ram", "disk", "gpu"]   # "gpu" = en yüksek GPU kullanımı (geriye uyumluluk)
METRIC_LABELS = {"cpu": "CPU", "ram": "RAM", "disk": "Disk", "gpu": "GPU"}

# GPU başına kayıtlar ayrı, uzun formatlı dosyada (gpu_YYYY-MM-DD.csv): GPU sayısı
# gün içinde değişse de (eGPU, sürücü çökmesi) başlık bozulmaz
GPU_COLUMNS = ["timestamp", "gpu_id", "name", "usage", "vram", "temp"]
GPU_PREFIX = "gpu:"           # timeline() sütunu: "gpu:<kart adı>"
FILE_PREFIXES = ("metrics", "gpu")

HIGH_USAGE_THRESHOLD = 80.0   # "yüksek kullanım" eşiği (%)
HIGH_COLUMN = f"%{HIGH_USAGE_THRESHOLD:.0f} üstü"  # örneklerin yüzde kaçı eşiğin üstünde
RETENTION_DAYS = 30           # bundan eski ham CSV dosyaları silinir
MAX_BUFFER_ROWS = 3600        # diske yazılamazsa bellekte tutulacak en fazla satır

RANGES = {
    "1h": dt.timedelta(hours=1),
    "24h": dt.timedelta(hours=24),
    "7d": dt.timedelta(days=7),
    "30d": dt.timedelta(days=30),
}

RANGE_LABELS = {
    "1h": "Son 1 saat",
    "24h": "Son 24 saat",
    "7d": "Son 7 gün",
    "30d": "Son 30 gün",
}

# Otomatik rapor aralığı -> raporun kapsadığı veri aralığı
REPORT_INTERVALS = {
    "off": None,
    "hourly": "1h",
    "daily": "24h",
    "weekly": "7d",
}

REPORT_INTERVAL_LABELS = {
    "off": "Kapalı",
    "hourly": "Saatlik",
    "daily": "Günlük",
    "weekly": "Haftalık",
}

DEFAULT_SETTINGS = {
    "theme": "dark",
    "report_interval": "off",
    "last_report_at": None,
    "gpu_selected": None,
}


# ---------------------------------------------------------------------------
# Ayarlar
# ---------------------------------------------------------------------------

def load_settings(path=SETTINGS_FILE):
    settings = dict(DEFAULT_SETTINGS)

    try:
        with open(path, encoding="utf-8") as handle:
            stored = json.load(handle)
    except FileNotFoundError:
        return settings
    except (OSError, json.JSONDecodeError) as error:
        raise AnalyticsError(f"Ayar dosyası okunamadı, varsayılanlar kullanılıyor ({error})") from error

    if isinstance(stored, dict):
        settings.update({key: stored[key] for key in DEFAULT_SETTINGS if key in stored})

    return settings


def save_settings(settings, path=SETTINGS_FILE):
    path = Path(path)

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp")

        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(settings, handle, indent=2, ensure_ascii=False)

        temp.replace(path)  # yarım yazılmış ayar dosyası bırakmamak için atomik değiştir

    except OSError as error:
        raise AnalyticsError(f"Ayarlar kaydedilemedi ({error})") from error


# ---------------------------------------------------------------------------
# Kayıt
# ---------------------------------------------------------------------------

def _format_value(value):
    if value is None:
        return ""

    try:
        value = float(value)
    except (TypeError, ValueError):
        return ""

    return "" if math.isnan(value) else f"{value:.1f}"


class MetricRecorder:
    """
    Her saniyelik ölçümü bellekte biriktirir, belirli aralıklarla günlük CSV
    dosyalarına ekler: metrics_YYYY-MM-DD.csv (genel) ve gpu_YYYY-MM-DD.csv (GPU başına).
    """

    def __init__(self, directory=METRICS_DIR, flush_every=10):
        self.directory = Path(directory)
        self.flush_every = flush_every
        self._buffer = []
        self._gpu_buffer = []

    def add(self, timestamp, values, gpus=()):
        """
        Ölçümü ekler. gpus: [(gpu_id, ad, kullanım, vram_yüzde, sıcaklık)].
        Diske yazma yapıldıysa True döner (hata olursa AnalyticsError).
        """

        stamp = timestamp.isoformat(timespec="seconds")
        day = timestamp.date()

        row = [stamp] + [_format_value(values.get(metric)) for metric in METRICS]
        self._buffer.append((day, row))

        for gpu_id, name, usage, vram, temp in gpus:
            self._gpu_buffer.append((day, [stamp, gpu_id, name, _format_value(usage),
                                           _format_value(vram), _format_value(temp)]))

        if len(self._buffer) >= self.flush_every:
            self.flush()
            return True

        return False

    def flush(self):
        """Bekleyen satırları diske yazar. Hata olursa AnalyticsError fırlatır."""

        errors = []

        for prefix, buffer, header, limit in (
                ("metrics", self._buffer, ["timestamp"] + METRICS, MAX_BUFFER_ROWS),
                ("gpu", self._gpu_buffer, GPU_COLUMNS, MAX_BUFFER_ROWS * 4)):
            try:
                self._write(prefix, buffer, header)
                buffer.clear()
            except OSError as error:
                # Disk doluysa/yazılamıyorsa bellek sınırsız büyümesin
                if len(buffer) > limit:
                    del buffer[:-limit]
                errors.append(error)

        if errors:
            raise AnalyticsError(f"Kayıt: metrikler diske yazılamadı ({errors[0]})") from errors[0]

    def _write(self, prefix, buffer, header):
        if not buffer:
            return

        self.directory.mkdir(parents=True, exist_ok=True)

        by_day = {}
        for day, row in buffer:
            by_day.setdefault(day, []).append(row)

        for day, rows in by_day.items():
            path = self.directory / f"{prefix}_{day.isoformat()}.csv"
            is_new = not path.exists()

            with open(path, "a", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                if is_new:
                    writer.writerow(header)
                writer.writerows(rows)

    def cleanup(self, keep_days=RETENTION_DAYS):
        """keep_days günden eski ham CSV dosyalarını siler; silinen sayısını döndürür."""

        cutoff = dt.date.today() - dt.timedelta(days=keep_days)
        removed = 0

        for prefix in FILE_PREFIXES:
            for path in self.directory.glob(f"{prefix}_*.csv"):
                day = _date_from_filename(path)

                if day and day < cutoff:
                    try:
                        path.unlink()
                        removed += 1
                    except OSError:
                        pass

        return removed


def _date_from_filename(path):
    try:
        return dt.date.fromisoformat(path.stem.partition("_")[2])
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Analiz
# ---------------------------------------------------------------------------

def load_metrics(range_key="24h", directory=METRICS_DIR, now=None):
    """Seçilen aralıktaki kayıtları zaman indeksli bir DataFrame olarak döndürür."""

    if range_key not in RANGES:
        raise AnalyticsError(f"Bilinmeyen aralık: {range_key}")

    since = (now or dt.datetime.now()) - RANGES[range_key]
    df = _read_daily_csvs("metrics", directory, since)

    if df is None:
        raise NoDataError(f"{RANGE_LABELS[range_key]} için kayıt bulunamadı")

    for metric in METRICS:
        df[metric] = pd.to_numeric(df.get(metric), errors="coerce")

    df = df.loc[df.index >= since, METRICS]

    if df.empty:
        raise NoDataError(f"{RANGE_LABELS[range_key]} için kayıt bulunamadı")

    return df


def _read_daily_csvs(prefix, directory, since):
    """since tarihinden itibaren günlük dosyaları birleştirir; zaman indeksli DataFrame ya da None."""

    files = [
        path for path in sorted(Path(directory).glob(f"{prefix}_*.csv"))
        if (day := _date_from_filename(path)) and day >= since.date()
    ]

    frames = []

    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")

            # Yazılırken okunan (ya da çökme sonrası kalan) yarım son satır,
            # eksik alanlarla "geçerli" görünebilir (ör. "20.0,5" -> RAM %5): at
            if not text.endswith("\n"):
                text = text[:text.rfind("\n") + 1]

            frames.append(pd.read_csv(io.StringIO(text), on_bad_lines="skip"))
        except (OSError, pd.errors.ParserError, pd.errors.EmptyDataError):
            continue

    if not frames:
        return None

    df = pd.concat(frames, ignore_index=True)
    df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce")
    df = df.dropna(subset=["timestamp"]).set_index("timestamp").sort_index()

    return df.loc[df.index >= since]


def load_gpu_metrics(range_key="24h", directory=METRICS_DIR, now=None):
    """
    GPU başına kayıtlar (uzun format: name, usage, vram, temp sütunları).
    GPU opsiyonel olduğu için veri yoksa hata değil, boş DataFrame döner.
    """

    if range_key not in RANGES:
        raise AnalyticsError(f"Bilinmeyen aralık: {range_key}")

    since = (now or dt.datetime.now()) - RANGES[range_key]
    df = _read_daily_csvs("gpu", directory, since)
    columns = ["name", "usage", "vram", "temp"]

    if df is None or "name" not in df:
        return pd.DataFrame(columns=columns, index=pd.DatetimeIndex([], name="timestamp"))

    for column in ("usage", "vram", "temp"):
        df[column] = pd.to_numeric(df.get(column), errors="coerce")

    df = df.dropna(subset=["name", "usage"])
    df["name"] = df["name"].astype(str)

    return df[columns]


def _has_gpu_data(gpu_df):
    return gpu_df is not None and not gpu_df.empty


def column_label(column):
    """timeline() sütun adı -> okunabilir etiket."""

    if column.startswith(GPU_PREFIX):
        return f"GPU · {column[len(GPU_PREFIX):]}"
    return METRIC_LABELS.get(column, column)


def available_metrics(df):
    """Hiç okunamamış (tamamen boş) metrikleri dışarıda bırakır, ör. GPU yoksa."""

    return [metric for metric in METRICS if df[metric].notna().any()]


def _stats_row(name, series):
    series = series.dropna()

    return {
        "Metrik": name,
        # Tüm değerler yüzde (%) cinsinden
        "Ortalama": round(series.mean(), 1),
        "Minimum": round(series.min(), 1),
        "Maksimum": round(series.max(), 1),
        "P95": round(series.quantile(0.95), 1),
        HIGH_COLUMN: round((series > HIGH_USAGE_THRESHOLD).mean() * 100, 1),
        "Örnek": int(series.size),
    }


def summarize(df, gpu_df=None):
    """
    Metrik başına istatistik tablosu. GPU başına kayıt varsa, toplu "GPU" satırı
    yerine her kart için ayrı satır yazılır.
    """

    per_gpu = _has_gpu_data(gpu_df)
    rows = [_stats_row(METRIC_LABELS[metric], df[metric])
            for metric in available_metrics(df) if not (per_gpu and metric == "gpu")]

    if per_gpu:
        for name, group in gpu_df.groupby("name", sort=True):
            rows.append(_stats_row(column_label(GPU_PREFIX + name), group["usage"]))

    return pd.DataFrame(rows)


def gpu_findings(gpu_df):
    """GPU başına VRAM ve sıcaklık yorumları (rapor için)."""

    if not _has_gpu_data(gpu_df):
        return []

    lines = []

    for name, group in gpu_df.groupby("name", sort=True):
        parts = []
        vram, temp = group["vram"].dropna(), group["temp"].dropna()

        if not vram.empty:
            parts.append(f"VRAM ort. %{vram.mean():.0f}, maks. %{vram.max():.0f}")
        if not temp.empty:
            parts.append(f"sıcaklık ort. {temp.mean():.0f} °C, maks. {temp.max():.0f} °C")
            if temp.max() >= 85:
                parts.append("yüksek sıcaklık: soğutmayı kontrol edin")

        if parts:
            lines.append(f"{name}: " + ", ".join(parts) + ".")

    return lines


def _resample_rule(df):
    span = df.index.max() - df.index.min()

    if span <= pd.Timedelta(hours=2):
        return "1min"
    if span <= pd.Timedelta(days=2):
        return "15min"
    if span <= pd.Timedelta(days=8):
        return "1h"
    return "6h"


def timeline(df, rule=None, gpu_df=None):
    """
    Grafik ve özet için, aralığa uygun periyotlarla ortalaması alınmış seri.
    GPU başına kayıt varsa toplu "gpu" sütunu yerine "gpu:<ad>" sütunları gelir.
    """

    rule = rule or _resample_rule(df)
    result = df[available_metrics(df)].resample(rule).mean()

    if _has_gpu_data(gpu_df):
        per_gpu = (gpu_df.reset_index()
                   .pivot_table(index="timestamp", columns="name", values="usage", aggfunc="mean")
                   .resample(rule).mean())
        per_gpu.columns = [GPU_PREFIX + str(name) for name in per_gpu.columns]
        result = result.drop(columns="gpu", errors="ignore").join(per_gpu, how="outer")

    return result.round(1).dropna(how="all")


def collect_basic_system_info():
    """Arayüz olmadan (komut satırından) rapor üretirken kullanılan sistem bilgisi."""

    import psutil

    return {
        "İşletim sistemi": f"{platform.system()} {platform.release()}",
        "Sürüm": platform.version(),
        "Bilgisayar adı": platform.node(),
        "İşlemci": platform.processor() or "-",
        "Çekirdek / Thread": f"{psutil.cpu_count(logical=False)} / {psutil.cpu_count(logical=True)}",
        "Toplam RAM": f"{psutil.virtual_memory().total / 1024 ** 3:.1f} GB",
    }


# ---------------------------------------------------------------------------
# Dışa aktarma
# ---------------------------------------------------------------------------

def _stamp(now=None):
    return (now or dt.datetime.now()).strftime("%Y%m%d_%H%M%S")


def export_summary_csv(range_key="24h", output_dir=REPORTS_DIR, directory=METRICS_DIR):
    """
    İki dosya üretir: istatistik özeti ve periyot ortalamaları.
    Türkçe Excel'de çift tıklayınca düzgün açılması için ';' ayırıcı,
    ',' ondalık ve UTF-8 BOM kullanılır.
    """

    df = load_metrics(range_key, directory)
    gpu_df = load_gpu_metrics(range_key, directory)
    output_dir = Path(output_dir)

    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        stamp = _stamp()

        summary_path = output_dir / f"ozet_{range_key}_{stamp}.csv"
        timeline_path = output_dir / f"zaman_serisi_{range_key}_{stamp}.csv"

        options = {"sep": ";", "decimal": ",", "encoding": "utf-8-sig"}

        summarize(df, gpu_df).to_csv(summary_path, index=False, **options)

        series = timeline(df, gpu_df=gpu_df).rename(columns=column_label)
        series.index.name = "Zaman"
        series.to_csv(timeline_path, **options)

    except OSError as error:
        raise AnalyticsError(f"CSV yazılamadı ({error})") from error

    return summary_path, timeline_path


# PDF her zaman açık renkli (yazdırılabilir) üretilir
_PDF_COLORS = {"cpu": "#0284C7", "ram": "#7C3AED", "disk": "#D97706", "gpu": "#0D9488"}
_PDF_GPU_COLORS = ["#0D9488", "#DB2777", "#65A30D", "#EA580C"]


def generate_pdf_report(range_key="24h", system_info=None, gpu_specs=None,
                        output_dir=REPORTS_DIR, directory=METRICS_DIR, title_suffix=""):
    """İki sayfalık PDF rapor: özet tablosu + zaman serisi grafikleri."""

    df = load_metrics(range_key, directory)
    gpu_df = load_gpu_metrics(range_key, directory)
    summary = summarize(df, gpu_df)
    series = timeline(df, gpu_df=gpu_df)
    metrics = list(series.columns)
    findings = _findings(summary) + gpu_findings(gpu_df)

    system_info = system_info or collect_basic_system_info()
    now = dt.datetime.now()

    output_dir = Path(output_dir)
    path = output_dir / f"rapor_{range_key}_{_stamp(now)}.pdf"

    try:
        output_dir.mkdir(parents=True, exist_ok=True)

        with PdfPages(path) as pdf:
            pdf.savefig(_summary_page(range_key, now, df, summary, findings, system_info,
                                      gpu_specs, title_suffix))
            pdf.savefig(_charts_page(range_key, series, metrics))

            info = pdf.infodict()
            info["Title"] = f"SystemWatch Raporu - {RANGE_LABELS[range_key]}"
            info["Author"] = "SystemWatch"

    except OSError as error:
        raise AnalyticsError(f"PDF yazılamadı ({error})") from error

    return path


def _summary_page(range_key, now, df, summary, findings, system_info, gpu_specs, title_suffix):
    fig = Figure(figsize=(8.27, 11.69))  # A4
    y = 0.95

    fig.text(0.08, y, "SystemWatch Sistem Raporu" + title_suffix,
             fontsize=20, fontweight="bold", color="#0F172A")
    y -= 0.03
    fig.text(0.08, y,
             f"{RANGE_LABELS[range_key]}  •  {df.index.min():%d.%m.%Y %H:%M} – "
             f"{df.index.max():%d.%m.%Y %H:%M}  •  Oluşturulma: {now:%d.%m.%Y %H:%M}",
             fontsize=9, color="#64748B")

    y -= 0.06
    fig.text(0.08, y, "Sistem Bilgisi", fontsize=13, fontweight="bold", color="#0F172A")

    for key, value in system_info.items():
        y -= 0.022
        fig.text(0.08, y, f"{key}:", fontsize=9, color="#64748B")
        fig.text(0.32, y, str(value)[:80], fontsize=9, color="#0F172A")

    for gpu in gpu_specs or []:
        y -= 0.022
        name = gpu.get("Model", "GPU")
        vram = gpu.get("VRAM")
        fig.text(0.08, y, "GPU:", fontsize=9, color="#64748B")
        fig.text(0.32, y, f"{name}" + (f" ({vram})" if vram else ""), fontsize=9, color="#0F172A")

    y -= 0.06
    fig.text(0.08, y, "Kullanım Özeti (%)", fontsize=13, fontweight="bold", color="#0F172A")

    ax = fig.add_axes([0.08, y - 0.04 - 0.035 * len(summary), 0.84, 0.035 * (len(summary) + 1)])
    ax.axis("off")

    table = ax.table(
        # Uzun GPU adları sabit genişlikli hücreye sığsın
        cellText=[[text if len(text) <= 30 else text[:29] + "…" for text in row]
                  for row in summary.astype(str).values],
        colLabels=list(summary.columns),
        colWidths=[0.31] + [0.115] * (len(summary.columns) - 1),
        cellLoc="center",
        loc="upper center",
    )
    table.auto_set_font_size(False)
    table.set_fontsize(8)
    table.scale(1, 1.6)

    for (row, _), cell in table.get_celld().items():
        cell.set_edgecolor("#CBD5E1")
        if row == 0:
            cell.set_facecolor("#E2E8F0")
            cell.set_text_props(fontweight="bold")

    y = y - 0.08 - 0.035 * len(summary)
    fig.text(0.08, y, "Değerlendirme", fontsize=13, fontweight="bold", color="#0F172A")

    for line in findings:
        y -= 0.025
        fig.text(0.08, y, "• " + line, fontsize=9, color="#0F172A")

    return fig


def _findings(summary):
    """Özet tablosundan okunabilir yorumlar üretir."""

    high_column = HIGH_COLUMN
    lines = []

    for _, row in summary.iterrows():
        name = row["Metrik"]

        if row[high_column] >= 25:
            lines.append(f"{name} sürenin %{row[high_column]} kadarında %{HIGH_USAGE_THRESHOLD:.0f} üstünde: "
                         f"darboğaz olabilir.")
        elif row["P95"] >= 90:
            lines.append(f"{name} kısa süreli zirvelere ulaşıyor (P95: %{row['P95']}).")
        else:
            lines.append(f"{name} normal seviyede (ortalama %{row['Ortalama']}).")

    return lines or ["Değerlendirilecek veri yok."]


def _charts_page(range_key, series, metrics):
    fig = Figure(figsize=(8.27, 11.69))
    fig.suptitle(f"Kullanım Grafikleri – {RANGE_LABELS[range_key]}",
                 fontsize=14, fontweight="bold", x=0.08, ha="left", y=0.96)

    # Tüm GPU'lar tek grafikte, diğer metrikler ayrı ayrı
    gpu_columns = [metric for metric in metrics if metric.startswith(GPU_PREFIX)]
    panels = [[metric] for metric in metrics if metric not in gpu_columns]
    if gpu_columns:
        panels.append(gpu_columns)

    for index, panel in enumerate(panels, start=1):
        ax = fig.add_subplot(len(panels), 1, index)

        for number, metric in enumerate(panel):
            color = (_PDF_GPU_COLORS[number % len(_PDF_GPU_COLORS)] if metric in gpu_columns
                     else _PDF_COLORS[metric])
            ax.plot(series.index, series[metric], color=color, linewidth=1.5,
                    label=column_label(metric))
            if len(panel) == 1:
                ax.fill_between(series.index, series[metric], alpha=0.15, color=color)

        ax.set_ylim(0, 100)
        ax.set_ylabel("GPU (%)" if panel is gpu_columns else f"{column_label(panel[0])} (%)")
        if len(panel) > 1:
            ax.legend(loc="upper left", fontsize=7)
        ax.grid(alpha=0.3)
        ax.tick_params(labelsize=8)
        ax.xaxis.set_major_formatter(DateFormatter("%d.%m %H:%M"))

    fig.subplots_adjust(left=0.1, right=0.95, top=0.92, bottom=0.06, hspace=0.35)
    fig.autofmt_xdate()

    return fig


def list_reports(output_dir=REPORTS_DIR):
    """Üretilmiş PDF/CSV raporlar, en yeni önce."""

    output_dir = Path(output_dir)

    if not output_dir.exists():
        return []

    files = [path for path in output_dir.iterdir() if path.suffix.lower() in (".pdf", ".csv")]
    return sorted(files, key=lambda path: path.stat().st_mtime, reverse=True)


# ---------------------------------------------------------------------------
# Otomatik rapor zamanlaması
# ---------------------------------------------------------------------------

def is_report_due(settings, now=None):
    interval = settings.get("report_interval", "off")
    range_key = REPORT_INTERVALS.get(interval)

    if not range_key or not settings.get("last_report_at"):
        return False

    try:
        last = dt.datetime.fromisoformat(settings["last_report_at"])
    except (TypeError, ValueError):
        return True

    return (now or dt.datetime.now()) - last >= RANGES[range_key]


def next_report_time(settings):
    range_key = REPORT_INTERVALS.get(settings.get("report_interval", "off"))

    if not range_key or not settings.get("last_report_at"):
        return None

    try:
        return dt.datetime.fromisoformat(settings["last_report_at"]) + RANGES[range_key]
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Komut satırı
# ---------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(description="SystemWatch analiz ve raporlama")
    sub = parser.add_subparsers(dest="command", required=True)

    for name, help_text in (("summary", "CSV özet üret"), ("report", "PDF rapor üret")):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("--range", choices=list(RANGES), default="24h")

    sub.add_parser("list", help="Üretilmiş raporları listele")

    args = parser.parse_args(argv)

    try:
        if args.command == "summary":
            for path in export_summary_csv(args.range):
                print(path)
        elif args.command == "report":
            print(generate_pdf_report(args.range))
        else:
            for path in list_reports():
                print(path)
    except AnalyticsError as error:
        print(f"Hata: {error}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
