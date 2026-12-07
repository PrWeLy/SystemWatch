import datetime as dt
import logging
import math
import os
import platform
import queue
import signal
import subprocess
import sys
import threading
import tkinter as tk
from collections import deque
from pathlib import Path
from tkinter import ttk, messagebox
from tkinter import font as tkfont

logging.basicConfig(
    level=logging.WARNING,  # üçüncü parti kütüphanelerin (matplotlib vb.) gürültüsünü kes
    format="%(asctime)s [%(levelname)s] %(message)s"
)
log = logging.getLogger("systemwatch")
log.setLevel(logging.INFO)

try:
    import psutil
    from matplotlib.figure import Figure
    from matplotlib.dates import DateFormatter
    from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
    import analytics
    from analytics import AnalyticsError, NoDataError, METRICS, METRIC_LABELS
except ImportError as error:
    sys.exit(
        f"Eksik bağımlılık: '{error.name}'.\n"
        f"Kurulum: pip install -r requirements.txt"
    )

from gpu import (
    GIB, OS_NAME, GpuMonitor, MetricUnavailableError, SystemWatchError, collect_gpu_specs,
)


# ---------------------------------------------------------------------------
# Platform yardımcıları
# ---------------------------------------------------------------------------


def get_disk_path():
    """İşletim sisteminin kurulu olduğu diskin kök yolunu döndürür."""

    if OS_NAME == "Windows":
        # Sistem her zaman C: üzerinde olmayabilir
        return os.environ.get("SystemDrive", "C:") + "\\"

    return "/"


def pick_font_family(root):
    """Bu sistemde gerçekten kurulu olan en uygun fontu seçer."""

    preferred = {
        "Windows": ["Segoe UI"],
        "Darwin": ["Helvetica Neue", "Helvetica"],
        "Linux": ["Inter", "Cantarell", "Noto Sans", "DejaVu Sans", "Liberation Sans"],
    }.get(OS_NAME, [])

    available = set(tkfont.families(root))

    for family in preferred + ["Arial", "Helvetica", "DejaVu Sans"]:
        if family in available:
            return family

    log.warning("Tercih edilen fontlar bulunamadı, Tk varsayılan fontu kullanılacak.")
    return tkfont.nametofont("TkDefaultFont", root=root).actual("family")


def open_path(path):
    """Dosyayı/klasörü işletim sisteminin varsayılan uygulamasıyla açar."""

    path = str(path)

    if OS_NAME == "Windows":
        os.startfile(path)  # noqa: Windows'a özgü
    elif OS_NAME == "Darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


# ---------------------------------------------------------------------------
# Temalar
# ---------------------------------------------------------------------------

THEMES = {
    "dark": {
        "bg": "#0F172A", "sidebar": "#172033", "card": "#1E293B",
        "text": "#F8FAFC", "text_soft": "#CBD5E1", "text_muted": "#94A3B8",
        "trough": "#334155", "hover": "#263449", "grid": "#475569", "border": "#334155",
        "accent": "#38BDF8", "accent_text": "#0F172A",
        "ok": "#4ADE80", "warn": "#F59E0B", "error": "#F87171",
        "metrics": {"cpu": "#38BDF8", "ram": "#A78BFA", "gpu": "#2DD4BF", "disk": "#F59E0B"},
        "gpu_series": ["#2DD4BF", "#F472B6", "#A3E635", "#FB923C"],
    },
    "light": {
        "bg": "#F1F5F9", "sidebar": "#FFFFFF", "card": "#FFFFFF",
        "text": "#0F172A", "text_soft": "#334155", "text_muted": "#64748B",
        "trough": "#E2E8F0", "hover": "#E2E8F0", "grid": "#CBD5E1", "border": "#E2E8F0",
        "accent": "#0284C7", "accent_text": "#FFFFFF",
        "ok": "#16A34A", "warn": "#D97706", "error": "#DC2626",
        "metrics": {"cpu": "#0284C7", "ram": "#7C3AED", "gpu": "#0D9488", "disk": "#D97706"},
        "gpu_series": ["#0D9488", "#DB2777", "#65A30D", "#EA580C"],
    },
}

THEME_LABELS = {"dark": "Karanlık", "light": "Aydınlık"}

UPDATE_INTERVAL_MS = 1000
HISTORY_LENGTH = 60
SCHEDULE_CHECK_EVERY = 60  # saniye
NOTICE_SECONDS = 6


# ---------------------------------------------------------------------------
# Veri toplama
# ---------------------------------------------------------------------------

def get_cpu_info():
    return {
        "physical": psutil.cpu_count(logical=False) or "?",
        "logical": psutil.cpu_count(logical=True) or "?",
        "usage": psutil.cpu_percent(interval=None),
    }


def get_ram_info():
    ram = psutil.virtual_memory()

    return {
        "total": round(ram.total / (1024 ** 3), 2),
        "used": round(ram.used / (1024 ** 3), 2),
        "available": round(ram.available / (1024 ** 3), 2),
        "usage": ram.percent,
    }


def get_disk_info(path):
    try:
        disk = psutil.disk_usage(path)
    except OSError as error:
        raise MetricUnavailableError("Disk", f"'{path}' okunamadı ({error})") from error

    return {
        "total": round(disk.total / (1024 ** 3), 2),
        "used": round(disk.used / (1024 ** 3), 2),
        "free": round(disk.free / (1024 ** 3), 2),
        "usage": disk.percent,
    }


def get_uptime():
    boot_time = dt.datetime.fromtimestamp(psutil.boot_time())
    return {"uptime": str(dt.datetime.now() - boot_time).split(".")[0]}


def safe_collect(name, collector):
    """
    Bir metriği okur. Hata olursa uygulamayı düşürmek yerine
    (None, hata_mesajı) döndürür.
    """

    try:
        return collector(), None
    except (MetricUnavailableError, AnalyticsError) as error:
        return None, str(error)
    except Exception as error:
        return None, f"{name}: beklenmeyen hata ({type(error).__name__}: {error})"


class SystemMonitor:
    """Tüm donanım ölçümlerini tek noktadan toplar."""

    def __init__(self, gpu):
        self.gpu = gpu
        self.disk_path = get_disk_path()
        psutil.cpu_percent(interval=None)  # ilk çağrı her zaman 0 döner; ölçümü başlat

    def static_info(self):
        """Çalışma boyunca değişmeyen bilgiler: bir kez okunur."""

        return {
            "İşletim sistemi": f"{platform.system()} {platform.release()}",
            "Sürüm": platform.version(),
            "CPU çekirdek": psutil.cpu_count(logical=False) or "?",
            "Mantıksal işlemci": psutil.cpu_count(logical=True) or "?",
            "Toplam RAM": f"{psutil.virtual_memory().total / 1024 ** 3:.2f} GB",
            "İzlenen disk": self.disk_path,
        }

    def read_all(self):
        """Her metriği ayrı ayrı okur; biri bozulursa diğerleri etkilenmez."""

        collectors = {
            "cpu": get_cpu_info,
            "ram": get_ram_info,
            "disk": lambda: get_disk_info(self.disk_path),
            "uptime": get_uptime,
        }

        data, errors = {}, []

        for name, collector in collectors.items():
            data[name], error = safe_collect(name, collector)

            if error:
                errors.append(error)

        if self.gpu.available:
            # Her kart ayrı okunur; biri bozulursa diğerleri gösterilmeye devam eder
            readings, gpu_errors = self.gpu.read_all()
            errors.extend(gpu_errors)
            usages = [reading.usage for reading in readings.values() if reading.usage is not None]
            data["gpu"] = {"usage": max(usages) if usages else None, "devices": readings}

        return data, errors


# ---------------------------------------------------------------------------
# Arayüz bileşenleri
# ---------------------------------------------------------------------------

class Page(tk.Frame):
    """Tüm sayfaların temeli: tema renkleri ve ortak yardımcılar."""

    title = ""
    subtitle = ""

    def __init__(self, parent, app):
        super().__init__(parent, bg=app.colors["bg"])
        self.app = app
        self.colors = app.colors
        self._header()
        self.build()

    def build(self):
        raise NotImplementedError

    def on_show(self):
        """Sayfa her görünür olduğunda çağrılır."""

    def alive(self):
        """Arka plan işi bittiğinde sayfa (tema değişimi vb. yüzünden) yok edilmiş olabilir."""

        try:
            return bool(self.winfo_exists())
        except tk.TclError:
            return False

    def _header(self):
        tk.Label(
            self, text=self.title, bg=self.colors["bg"], fg=self.colors["text"],
            font=self.app.font(24, "bold")
        ).pack(anchor="w", padx=35, pady=(30, 5))

        tk.Label(
            self, text=self.subtitle, bg=self.colors["bg"], fg=self.colors["text_muted"],
            font=self.app.font(10)
        ).pack(anchor="w", padx=37, pady=(0, 20))

    def section(self, parent=None, title=None, **pack):
        frame = tk.Frame(parent or self, bg=self.colors["card"])
        frame.pack(**({"fill": "x", "padx": 35, "pady": (0, 15)} | pack))

        if title:
            tk.Label(
                frame, text=title, bg=self.colors["card"], fg=self.colors["text"],
                font=self.app.font(13, "bold")
            ).pack(anchor="w", padx=20, pady=(16, 10))

        return frame

    def label(self, parent, text="", muted=False, size=10, bold=False, **options):
        return tk.Label(
            parent, text=text, bg=parent["bg"],
            fg=self.colors["text_muted" if muted else "text_soft"],
            font=self.app.font(size, "bold" if bold else "normal"),
            justify="left", **options
        )

    def button(self, parent, text, command, primary=False):
        c = self.colors
        bg = c["accent"] if primary else c["trough"]
        fg = c["accent_text"] if primary else c["text"]

        return tk.Button(
            parent, text=text, command=command, bg=bg, fg=fg,
            activebackground=c["hover"], activeforeground=c["text"],
            relief="flat", bd=0, highlightthickness=0, padx=14, pady=6, cursor="hand2",
            font=self.app.font(10, "bold" if primary else "normal")
        )

    def radio(self, parent, text, variable, value, command):
        c = self.colors

        return tk.Radiobutton(
            parent, text=text, variable=variable, value=value, command=command,
            bg=parent["bg"], fg=c["text_soft"], selectcolor=c["bg"],
            activebackground=parent["bg"], activeforeground=c["accent"],
            highlightthickness=0, font=self.app.font(10), cursor="hand2"
        )

    def range_combobox(self, parent, default="24h", command=None):
        labels = list(analytics.RANGE_LABELS.values())
        box = ttk.Combobox(parent, values=labels, state="readonly", width=14,
                           font=self.app.font(10))
        box.set(analytics.RANGE_LABELS[default])

        if command:
            box.bind("<<ComboboxSelected>>", lambda _: command())

        return box

    @staticmethod
    def range_key(box):
        reverse = {label: key for key, label in analytics.RANGE_LABELS.items()}
        return reverse.get(box.get(), "24h")

    def style_axes(self, fig, *axes):
        c = self.colors
        fig.set_facecolor(c["bg"])

        for ax in axes:
            ax.set_facecolor(c["card"])
            ax.tick_params(colors=c["text_muted"], labelsize=8)
            ax.grid(color=c["grid"], alpha=0.4)
            ax.title.set_color(c["text"])
            ax.yaxis.label.set_color(c["text_muted"])

            for spine in ax.spines.values():
                spine.set_color(c["border"])


class MetricCard(tk.Frame):

    def __init__(self, parent, app, title, metric):
        c = app.colors
        super().__init__(parent, bg=c["card"], height=180)
        self.pack_propagate(False)
        self.app = app

        self.header = tk.Frame(self, bg=c["card"])
        self.header.pack(fill="x", padx=18, pady=(18, 8))

        tk.Label(
            self.header, text=title, bg=c["card"], fg=c["text_muted"], font=app.font(10, "bold")
        ).pack(side="left")

        self.value_label = tk.Label(
            self, text="—", bg=c["card"], fg=c["metrics"][metric], font=app.font(23, "bold")
        )
        self.value_label.pack(anchor="w", padx=18)

        # Bar değerin hemen altında: uzun açıklama metni (ör. GPU adı) onu kesemez
        self.bar = ttk.Progressbar(
            self, orient="horizontal", mode="determinate", maximum=100,
            style=f"{metric}.Horizontal.TProgressbar"
        )

        self.detail_label = tk.Label(
            self, text="", bg=c["card"], fg=c["text_muted"], font=app.font(9),
            wraplength=170, justify="left"
        )
        self.detail_label.pack(anchor="w", padx=18, pady=(8, 0))
        self.show_bar(True)

        # Kart daraldıkça açıklama metni kesilmek yerine alt satıra geçsin
        self.bind("<Configure>", lambda event: self.detail_label.config(
            wraplength=max(event.width - 36, 60)))

    def add_selector(self, values, current, command):
        """Başlığın sağına seçim kutusu (ör. birden fazla GPU varsa)."""

        box = ttk.Combobox(self.header, values=values, state="readonly", width=5,
                           font=self.app.font(9))
        box.current(current)
        box.bind("<<ComboboxSelected>>", lambda _: command(box.current()))

        # ttk combobox fare tekerleğiyle değer değiştirir: sayfa üzerinde gezinirken
        # yanlışlıkla GPU değişmesin
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            box.bind(sequence, lambda _: "break")

        box.pack(side="right")
        return box

    def show_bar(self, visible):
        if visible and not self.bar.winfo_manager():
            self.bar.pack(fill="x", padx=18, pady=(10, 0), before=self.detail_label)
        elif not visible and self.bar.winfo_manager():
            self.bar.pack_forget()

    def update_value(self, usage, detail):
        """usage None ise kartı 'N/A' durumuna alır."""

        if usage is None:
            self.value_label.config(text="N/A")
            self.detail_label.config(text=detail or "Okunamadı")
            self.bar["value"] = 0
            return

        self.value_label.config(text=f"{usage:.0f}%")
        self.detail_label.config(text=detail)
        self.bar["value"] = usage

    def set_unavailable(self, reason):
        self.update_value(None, reason)
        self.show_bar(False)  # ölçülemeyen metrik için boş bar gösterme


def gpu_detail(device, reading):
    """GPU kartının alt satırı: ad, altında VRAM · sıcaklık."""

    if not device.monitored:
        return f"{device.label}: {device.reason}"
    if reading is None:
        return device.label
    if reading.error:
        return f"{device.label}: {reading.error}"

    stats = []

    if reading.vram_used is not None and reading.vram_total:
        stats.append(f"{reading.vram_used / GIB:.1f} / {reading.vram_total / GIB:.1f} GB")
    if reading.temp is not None:
        stats.append(f"{reading.temp:.0f} °C")

    return "\n".join([device.label] + ([" · ".join(stats)] if stats else []))


# ---------------------------------------------------------------------------
# Sayfalar
# ---------------------------------------------------------------------------

class DashboardPage(Page):
    title = "System Overview"
    subtitle = "Gerçek zamanlı donanım izleme ve sistem performansı"

    def build(self):
        c = self.colors
        app = self.app

        cards_frame = tk.Frame(self, bg=c["bg"])
        cards_frame.pack(fill="x", padx=35, pady=(0, 15))

        self.cards = {}

        for column, (metric, title) in enumerate(
                (("cpu", "CPU USAGE"), ("ram", "RAM USAGE"), ("gpu", "GPU USAGE"), ("disk", "DISK USAGE"))):
            # Eşit genişlikte sütunlar: pencere daralınca kartlar da daralır, taşmaz
            cards_frame.columnconfigure(column, weight=1, uniform="cards")
            card = MetricCard(cards_frame, app, title, metric)
            card.grid(row=0, column=column, sticky="ew", padx=(0 if column == 0 else 12, 0))
            self.cards[metric] = card

        devices = app.gpu.devices

        if not devices:
            self.cards["gpu"].set_unavailable(app.gpu.reason)
        elif len(devices) > 1:
            current = next(i for i, device in enumerate(devices) if device.id == app.selected_gpu_id)
            self.cards["gpu"].add_selector(
                [f"GPU {index}" for index in range(len(devices))], current, self.select_gpu)

        info = self.section(title="System Information")

        lines = "\n".join(f"{key}: {value}" for key, value in app.static_info.items())
        self.label(info, lines).pack(anchor="w", padx=20)

        self.uptime_label = self.label(info, "Çalışma süresi: -")
        self.uptime_label.pack(anchor="w", padx=20, pady=(0, 14))

        charts = tk.Frame(self, bg=c["bg"])
        charts.pack(fill="both", expand=True, padx=35, pady=(0, 10))

        self.fig = Figure(figsize=(9, 3.0), dpi=100)
        self.axes = {}
        self.lines = {}

        for index, metric in enumerate(("cpu", "ram"), start=1):
            ax = self.fig.add_subplot(1, 2, index)
            ax.set_title(f"{METRIC_LABELS[metric]} Usage")
            ax.set_ylim(0, 100)
            ax.set_xlim(0, HISTORY_LENGTH)
            ax.set_ylabel("Usage (%)")
            self.lines[metric], = ax.plot([], [], color=c["metrics"][metric], linewidth=2)
            self.axes[metric] = ax

        self.style_axes(self.fig, *self.axes.values())
        self.fig.tight_layout()

        self.canvas = FigureCanvasTkAgg(self.fig, master=charts)
        self.canvas.get_tk_widget().pack(fill="both", expand=True)

    def on_show(self):
        self.refresh(self.app.latest)

    def refresh(self, data):
        cpu = data.get("cpu")
        self.cards["cpu"].update_value(
            cpu and cpu["usage"], cpu and f"{cpu['physical']} Cores / {cpu['logical']} Threads")

        ram = data.get("ram")
        self.cards["ram"].update_value(
            ram and ram["usage"], ram and f"{ram['used']} GB / {ram['total']} GB")

        disk = data.get("disk")
        self.cards["disk"].update_value(
            disk and disk["usage"], disk and f"{disk['used']} GB / {disk['total']} GB")

        self.refresh_gpu(data)

        uptime = data.get("uptime")
        self.uptime_label.config(text=f"Çalışma süresi: {uptime['uptime'] if uptime else '-'}")

        for metric, line in self.lines.items():
            values = list(self.app.history[metric])
            line.set_data(range(len(values)), values)

        self.canvas.draw_idle()

    def refresh_gpu(self, data):
        device = self.app.gpu.device(self.app.selected_gpu_id)

        if device is None:
            return  # hiç GPU yok: kart build() sırasında "N/A" yapıldı

        card = self.cards["gpu"]
        reading = ((data.get("gpu") or {}).get("devices") or {}).get(device.id)

        card.show_bar(device.monitored)
        card.update_value(reading.usage if reading else None, gpu_detail(device, reading))

    def select_gpu(self, index):
        self.app.settings["gpu_selected"] = self.app.gpu.devices[index].id
        self.app.save_settings()
        self.refresh_gpu(self.app.latest)


class HistoryPage(Page):
    title = "History"
    subtitle = "Kaydedilen metriklerin analizi (her saniye kaydedilir, 30 gün saklanır)"

    def build(self):
        c = self.colors
        self._request = 0

        toolbar = tk.Frame(self, bg=c["bg"])
        toolbar.pack(fill="x", padx=35, pady=(0, 12))

        self.label(toolbar, "Aralık:", muted=True).pack(side="left", padx=(0, 8))
        self.range_box = self.range_combobox(toolbar, default="1h", command=self.analyze)
        self.range_box.pack(side="left")

        self.button(toolbar, "CSV özeti dışa aktar", self.export_csv, primary=True).pack(side="right")
        self.button(toolbar, "Yenile", self.analyze).pack(side="right", padx=(0, 8))

        self.state_label = self.label(self, "", muted=True, size=9)
        self.state_label.pack(anchor="w", padx=37, pady=(0, 8))

        table_frame = self.section(title="Özet İstatistikler (%)")

        self.table = ttk.Treeview(table_frame, show="headings", height=4)
        self.table.pack(fill="x", padx=20, pady=(0, 16))

        charts = tk.Frame(self, bg=c["bg"])
        charts.pack(fill="both", expand=True, padx=35, pady=(0, 10))

        self.fig = Figure(figsize=(9, 3.0), dpi=100)
        self.ax = self.fig.add_subplot(111)
        self.style_axes(self.fig, self.ax)

        self.canvas = FigureCanvasTkAgg(self.fig, master=charts)
        self.canvas.get_tk_widget().pack(fill="both", expand=True)

    def on_show(self):
        self.analyze()

    def analyze(self):
        range_key = self.range_key(self.range_box)
        self._request += 1
        request = self._request

        self.app.flush_recorder()
        self.state_label.config(text="Analiz ediliyor...", fg=self.colors["text_muted"])

        def work():
            df = analytics.load_metrics(range_key)
            gpu_df = analytics.load_gpu_metrics(range_key)
            return df, analytics.summarize(df, gpu_df), analytics.timeline(df, gpu_df=gpu_df)

        self.app.run_background(
            work,
            lambda result: self._show_result(request, range_key, result),
            lambda error: self._show_error(request, error),
        )

    def _show_result(self, request, range_key, result):
        # Kullanıcı bu arada aralığı değiştirdiyse eski sonucu gösterme
        if not self.alive() or request != self._request:
            return

        df, summary, series = result

        self.state_label.config(
            text=f"{analytics.RANGE_LABELS[range_key]}  •  {len(df):,} ölçüm  •  "
                 f"{df.index.min():%d.%m.%Y %H:%M} – {df.index.max():%d.%m.%Y %H:%M}".replace(",", "."),
            fg=self.colors["text_muted"],
        )

        columns = list(summary.columns)
        self.table["columns"] = columns

        for column in columns:
            self.table.heading(column, text=column)
            self.table.column(column, anchor="center", width=110, stretch=True)

        self.table.delete(*self.table.get_children())
        self.table.configure(height=max(4, len(summary)))

        for row in summary.itertuples(index=False):
            self.table.insert("", "end", values=list(row))

        self.ax.clear()
        gpu_colors = self.colors["gpu_series"]
        gpu_index = 0

        for metric in series.columns:
            if metric.startswith(analytics.GPU_PREFIX):
                color = gpu_colors[gpu_index % len(gpu_colors)]
                gpu_index += 1
            else:
                color = self.colors["metrics"][metric]

            self.ax.plot(series.index, series[metric], label=analytics.column_label(metric),
                         color=color, linewidth=1.8)

        self.ax.set_ylim(0, 100)
        self.ax.set_ylabel("Ortalama kullanım (%)")
        self.ax.set_title("Kullanım geçmişi")
        self.ax.xaxis.set_major_formatter(
            DateFormatter("%H:%M" if range_key in ("1h", "24h") else "%d.%m"))
        legend = self.ax.legend(loc="upper left", fontsize=8, ncols=len(series.columns))
        legend.get_frame().set_facecolor(self.colors["card"])
        legend.get_frame().set_edgecolor(self.colors["border"])

        for text in legend.get_texts():
            text.set_color(self.colors["text_soft"])

        self.style_axes(self.fig, self.ax)
        self.fig.tight_layout()
        self.canvas.draw_idle()

    def _show_error(self, request, error):
        if not self.alive() or request != self._request:
            return

        if isinstance(error, NoDataError):
            text = f"{error}. Uygulama açık kaldıkça veri birikir."
            color = self.colors["text_muted"]
        else:
            text = f"Analiz başarısız: {error}"
            color = self.colors["error"]

        self.state_label.config(text=text, fg=color)
        self.table.delete(*self.table.get_children())
        self.ax.clear()
        self.style_axes(self.fig, self.ax)
        self.canvas.draw_idle()

    def export_csv(self):
        range_key = self.range_key(self.range_box)
        self.app.flush_recorder()

        def done(paths):
            self.app.notify(f"CSV özet oluşturuldu: {paths[0].name}, {paths[1].name}", "ok")
            self.app.refresh_page("reports")

        self.app.run_background(
            lambda: analytics.export_summary_csv(range_key),
            done,
            lambda error: self.app.notify(f"CSV oluşturulamadı: {error}", "error"),
        )


class ReportsPage(Page):
    title = "Reports"
    subtitle = "PDF raporlar: elle veya belirli aralıklarla otomatik"

    def build(self):
        c = self.colors
        app = self.app

        manual = self.section(title="Manuel Rapor")
        row = tk.Frame(manual, bg=c["card"])
        row.pack(fill="x", padx=20, pady=(0, 16))

        self.label(row, "Kapsam:", muted=True).pack(side="left", padx=(0, 8))
        self.range_box = self.range_combobox(row, default="24h")
        self.range_box.pack(side="left")
        self.button(row, "PDF rapor oluştur", self.create_report, primary=True).pack(side="left", padx=12)

        auto = self.section(title="Otomatik Rapor")
        options = tk.Frame(auto, bg=c["card"])
        options.pack(fill="x", padx=20)

        self.interval = tk.StringVar(value=app.settings["report_interval"])

        for key, text in analytics.REPORT_INTERVAL_LABELS.items():
            self.radio(options, text, self.interval, key, self.change_interval).pack(side="left", padx=(0, 16))

        self.schedule_label = self.label(auto, "", muted=True, size=9)
        self.schedule_label.pack(anchor="w", padx=20, pady=(6, 16))
        auto.bind("<Configure>", lambda event: self.schedule_label.config(
            wraplength=max(event.width - 40, 200)))

        files = self.section(title="Oluşturulan Raporlar", fill="both", expand=True)

        buttons = tk.Frame(files, bg=c["card"])
        buttons.pack(fill="x", padx=20, pady=(0, 10))
        self.button(buttons, "Aç", self.open_selected).pack(side="left")
        self.button(buttons, "Klasörü aç", self.open_folder).pack(side="left", padx=8)
        self.button(buttons, "Listeyi yenile", self.refresh_list).pack(side="left")

        table_frame = tk.Frame(files, bg=c["card"])
        table_frame.pack(fill="both", expand=True, padx=20, pady=(0, 16))

        self.table = ttk.Treeview(
            table_frame, columns=("name", "type", "date", "size"), show="headings", height=8)

        for column, text, width in (("name", "Dosya", 320), ("type", "Tür", 70),
                                    ("date", "Tarih", 140), ("size", "Boyut", 80)):
            self.table.heading(column, text=text)
            self.table.column(column, width=width, anchor="w" if column == "name" else "center")

        scrollbar = ttk.Scrollbar(table_frame, orient="vertical", command=self.table.yview)
        self.table.configure(yscrollcommand=scrollbar.set)
        self.table.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.table.bind("<Double-1>", lambda _: self.open_selected())

        self._paths = {}

    def on_show(self):
        self.refresh_list()
        self.update_schedule_label()

    def create_report(self):
        self.app.generate_report(self.range_key(self.range_box))

    def change_interval(self):
        value = self.interval.get()
        self.app.settings["report_interval"] = value
        # Saymaya şimdi başla: ilk rapor bir aralık sonra
        self.app.settings["last_report_at"] = (
            None if value == "off" else dt.datetime.now().isoformat(timespec="seconds"))
        self.app.save_settings()
        self.update_schedule_label()

    def update_schedule_label(self):
        settings = self.app.settings
        next_time = analytics.next_report_time(settings)

        if settings["report_interval"] == "off" or not next_time:
            text = "Otomatik rapor kapalı."
        else:
            text = (f"{analytics.REPORT_INTERVAL_LABELS[settings['report_interval']]} rapor açık  •  "
                    f"Sonraki rapor: {next_time:%d.%m.%Y %H:%M}\n"
                    f"Uygulama kapalıyken rapor üretilmez; açılınca kaçırılan rapor bir kez oluşturulur.")

        self.schedule_label.config(text=text)

    def refresh_list(self):
        self.table.delete(*self.table.get_children())
        self._paths.clear()

        try:
            reports = analytics.list_reports()
        except OSError as error:
            self.app.notify(f"Rapor klasörü okunamadı: {error}", "error")
            return

        for path in reports:
            stat = path.stat()
            item = self.table.insert("", "end", values=(
                path.name,
                path.suffix[1:].upper(),
                f"{dt.datetime.fromtimestamp(stat.st_mtime):%d.%m.%Y %H:%M}",
                f"{max(stat.st_size / 1024, 1):.0f} KB",
            ))
            self._paths[item] = path

    def open_selected(self):
        selection = self.table.selection()

        if not selection:
            self.app.notify("Önce listeden bir rapor seçin.", "warn")
            return

        self.app.open(self._paths[selection[0]])

    def open_folder(self):
        analytics.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        self.app.open(analytics.REPORTS_DIR)


class SettingsPage(Page):
    title = "Settings"
    subtitle = "Görünüm, donanım bilgileri ve veri"

    def build(self):
        c = self.colors
        app = self.app

        theme = self.section(title="Tema")
        options = tk.Frame(theme, bg=c["card"])
        options.pack(fill="x", padx=20, pady=(0, 16))

        self.theme_var = tk.StringVar(value=app.settings["theme"])

        for key, text in THEME_LABELS.items():
            # after_idle: arayüz yeniden kurulurken bu buton da yok ediliyor;
            # kendi tıklama olayının içinde yok edilmesin
            self.radio(options, text, self.theme_var, key,
                       lambda: app.after_idle(app.set_theme, self.theme_var.get())
                       ).pack(side="left", padx=(0, 16))

        self.gpu_section = self.section(title="GPU Spesifikasyonları")
        self.gpu_body = tk.Frame(self.gpu_section, bg=c["card"])
        self.gpu_body.pack(fill="x", padx=20, pady=(0, 16))

        data = self.section(title="Veri")
        self.label(
            data,
            f"Veri klasörü: {analytics.DATA_DIR}\n"
            f"Ham ölçümler {analytics.RETENTION_DAYS} günden eskiyse otomatik silinir."
        ).pack(anchor="w", padx=20)

        self.button(data, "Veri klasörünü aç", self.open_data_dir).pack(anchor="w", padx=20, pady=(10, 16))

    def on_show(self):
        self.app.load_gpu_specs()
        self.render_gpu_specs()

    def render_gpu_specs(self):
        if not self.alive():
            return

        for child in self.gpu_body.winfo_children():
            child.destroy()

        app = self.app

        if app.gpu_specs_error:
            self.label(self.gpu_body, f"GPU bilgisi okunamadı: {app.gpu_specs_error}").pack(anchor="w")
            return

        if app.gpu_specs is None:
            self.label(self.gpu_body, "Yükleniyor...", muted=True).pack(anchor="w")
            return

        if not app.gpu_specs:
            self.label(self.gpu_body, "Ekran kartı bulunamadı.", muted=True).pack(anchor="w")
            return

        for index, spec in enumerate(app.gpu_specs):
            block = tk.Frame(self.gpu_body, bg=self.colors["card"])
            block.pack(fill="x", pady=(0 if index == 0 else 12, 0))

            for row, (key, value) in enumerate(spec.items()):
                self.label(block, key, muted=True).grid(row=row, column=0, sticky="w", padx=(0, 24))
                self.label(block, str(value), bold=(key == "Model")).grid(row=row, column=1, sticky="w")

    def open_data_dir(self):
        analytics.DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.app.open(analytics.DATA_DIR)


# ---------------------------------------------------------------------------
# Uygulama
# ---------------------------------------------------------------------------

class SystemWatchApp(tk.Tk):

    PAGES = (
        ("dashboard", "Dashboard", DashboardPage),
        ("history", "History", HistoryPage),
        ("reports", "Reports", ReportsPage),
        ("settings", "Settings", SettingsPage),
    )

    def __init__(self):
        super().__init__()

        self.title("SystemWatch")
        self.geometry("1200x780")
        self.minsize(1000, 650)

        self.font_family = pick_font_family(self)
        self.style = ttk.Style(self)
        self.style.theme_use("clam")

        self.errors = []
        self._logged_errors = set()
        self.notice = None

        try:
            self.settings = analytics.load_settings()
        except AnalyticsError as error:
            self.settings = dict(analytics.DEFAULT_SETTINGS)
            self.notify(str(error), "warn")

        if self.settings["theme"] not in THEMES:
            self.settings["theme"] = "dark"

        self.gpu = GpuMonitor()
        self.monitor = SystemMonitor(self.gpu)
        self.static_info = self.monitor.static_info()

        self.recorder = analytics.MetricRecorder()
        self.recorder_error = None

        try:
            removed = self.recorder.cleanup()
            if removed:
                log.info("%d eski ölçüm dosyası silindi", removed)
        except OSError as error:
            log.warning("Eski ölçümler temizlenemedi: %s", error)

        self.history = {metric: deque(maxlen=HISTORY_LENGTH) for metric in METRICS}
        self.latest = {}

        self.gpu_specs = None
        self.gpu_specs_error = None
        self._gpu_specs_loading = False

        self.report_running = False
        self._tasks = queue.Queue()
        self._threads = []

        self.running = True
        self.update_job = None
        self.tick_count = 0
        self.current_page = "dashboard"

        self.build_ui()

        self.protocol("WM_DELETE_WINDOW", self.shutdown)
        self.after(100, self._poll_tasks)
        self.tick()

    # --- tema ve yapı -----------------------------------------------------

    @property
    def colors(self):
        return THEMES[self.settings["theme"]]

    @property
    def selected_gpu_id(self):
        """Kayıtlı seçim hâlâ varsa o, yoksa ilk izlenebilen kart, o da yoksa ilk kart."""

        devices = self.gpu.devices
        ids = {device.id for device in devices}

        if self.settings.get("gpu_selected") in ids:
            return self.settings["gpu_selected"]

        preferred = self.gpu.monitored or devices
        return preferred[0].id if preferred else None

    def font(self, size, weight="normal"):
        return (self.font_family, size, weight)

    def _configure_styles(self):
        c = self.colors
        style = self.style

        for metric, color in c["metrics"].items():
            style.configure(f"{metric}.Horizontal.TProgressbar",
                            troughcolor=c["trough"], background=color,
                            bordercolor=c["trough"], lightcolor=color, darkcolor=color)

        style.configure("Treeview", background=c["card"], fieldbackground=c["card"],
                        foreground=c["text_soft"], bordercolor=c["border"], rowheight=26,
                        font=self.font(10))
        style.configure("Treeview.Heading", background=c["sidebar"], foreground=c["text_muted"],
                        bordercolor=c["border"], relief="flat", font=self.font(9, "bold"))
        style.map("Treeview", background=[("selected", c["accent"])],
                  foreground=[("selected", c["accent_text"])])
        style.map("Treeview.Heading", background=[("active", c["hover"])])

        # clam teması 3B kenar için lightcolor/darkcolor kullanır: ayarlanmazsa beyaz kalır
        style.configure("TCombobox", fieldbackground=c["card"], background=c["trough"],
                        foreground=c["text"], arrowcolor=c["text"], bordercolor=c["border"],
                        lightcolor=c["trough"], darkcolor=c["trough"])
        style.map("TCombobox",
                  fieldbackground=[("readonly", c["trough"])],
                  background=[("readonly", c["trough"]), ("active", c["hover"])],
                  foreground=[("readonly", c["text"])],
                  selectbackground=[("readonly", c["trough"])],
                  selectforeground=[("readonly", c["text"])])

        style.configure("Vertical.TScrollbar", background=c["trough"], troughcolor=c["card"],
                        bordercolor=c["card"], arrowcolor=c["text_muted"],
                        lightcolor=c["trough"], darkcolor=c["trough"])
        style.map("Vertical.TScrollbar", background=[("active", c["hover"])])

        # Combobox açılır listesi klasik Tk widget'ı: option veritabanıyla renklendirilir
        self.option_add("*TCombobox*Listbox.background", c["card"])
        self.option_add("*TCombobox*Listbox.foreground", c["text"])
        self.option_add("*TCombobox*Listbox.selectBackground", c["accent"])
        self.option_add("*TCombobox*Listbox.selectForeground", c["accent_text"])

    def build_ui(self):
        """Tüm arayüzü (tema değişiminde yeniden) kurar. Ölçüm geçmişi korunur."""

        for child in self.winfo_children():
            child.destroy()

        c = self.colors
        self.configure(bg=c["bg"])
        self._configure_styles()

        sidebar = tk.Frame(self, bg=c["sidebar"], width=220)
        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)

        tk.Label(
            sidebar, text="SYSTEMWATCH", bg=c["sidebar"], fg=c["accent"], font=self.font(17, "bold")
        ).pack(pady=(30, 40))

        self.nav_buttons = {}

        for key, label, _ in self.PAGES:
            button = tk.Button(
                sidebar, text=label, command=lambda page=key: self.show_page(page),
                bg=c["sidebar"], fg=c["text_soft"], font=self.font(11),
                relief="flat", bd=0, highlightthickness=0, anchor="w", padx=25, pady=12, cursor="hand2",
                activebackground=c["hover"], activeforeground=c["accent"]
            )
            button.pack(fill="x")
            self.nav_buttons[key] = button

        content = tk.Frame(self, bg=c["bg"])
        content.pack(side="right", fill="both", expand=True)

        # Durum çubuğu sayfalardan ÖNCE paketlenir ki pencere küçülünce kaybolmasın
        self.status_label = tk.Label(
            content, text="", bg=c["bg"], fg=c["text_muted"], font=self.font(9), anchor="w"
        )
        self.status_label.pack(side="bottom", fill="x", padx=35, pady=(0, 10))

        container = tk.Frame(content, bg=c["bg"])
        container.pack(fill="both", expand=True)

        self.pages = {key: page_class(container, self) for key, _, page_class in self.PAGES}
        self.show_page(self.current_page)
        self.render_status()

    def show_page(self, key):
        c = self.colors
        self.current_page = key

        for page_key, page in self.pages.items():
            page.pack_forget()
            button = self.nav_buttons[page_key]
            active = page_key == key
            button.config(bg=c["hover"] if active else c["sidebar"],
                          fg=c["accent"] if active else c["text_soft"])

        self.pages[key].pack(fill="both", expand=True)
        self.pages[key].on_show()

    def refresh_page(self, key):
        """Sayfa görünürse verisini yeniler."""

        if self.current_page == key:
            self.pages[key].on_show()

    def set_theme(self, name):
        if name == self.settings["theme"] or name not in THEMES:
            return

        self.settings["theme"] = name
        self.save_settings()
        self.build_ui()

    # --- ölçüm döngüsü ----------------------------------------------------

    def tick(self):
        try:
            self._tick()
        except Exception as error:
            message = f"Arayüz güncellenemedi: {type(error).__name__}: {error}"

            if message not in self._logged_errors:
                log.exception(message)
                self._logged_errors.add(message)

            self.errors = [message]
            self.render_status()
        finally:
            # Hata olsa bile döngü durmaz
            if self.running:
                self.update_job = self.after(UPDATE_INTERVAL_MS, self.tick)

    def _tick(self):
        data, errors = self.monitor.read_all()
        values = {metric: (data.get(metric) or {}).get("usage") for metric in METRICS}

        for metric in METRICS:
            value = values[metric]
            self.history[metric].append(math.nan if value is None else value)

        gpu_rows = []
        readings = (data.get("gpu") or {}).get("devices") or {}

        for device in self.gpu.monitored:
            reading = readings.get(device.id)
            if reading and reading.usage is not None:
                gpu_rows.append((device.id, device.label, reading.usage,
                                 reading.vram_percent, reading.temp))

        try:
            if self.recorder.add(dt.datetime.now(), values, gpu_rows):
                self.recorder_error = None
        except AnalyticsError as error:
            self.recorder_error = str(error)

        if self.recorder_error:
            errors.append(self.recorder_error)

        self.latest = data
        self.tick_count += 1

        if self.tick_count % SCHEDULE_CHECK_EVERY == 1:
            self._check_report_schedule()

        if self.current_page == "dashboard":
            self.pages["dashboard"].refresh(data)

        self._log_new_errors(errors)
        self.errors = errors
        self.render_status()

    def flush_recorder(self):
        """Analizden önce bekleyen ölçümleri diske yazar."""

        try:
            self.recorder.flush()
            self.recorder_error = None
        except AnalyticsError as error:
            self.recorder_error = str(error)

    # --- durum çubuğu -----------------------------------------------------

    def _log_new_errors(self, errors):
        """Aynı hatayı her saniye loglamamak için sadece yeni/düzelen hataları yazar."""

        current = set(errors)

        for error in current - self._logged_errors:
            log.warning(error)

        for error in self._logged_errors - current:
            log.info("Düzeldi: %s", error)

        self._logged_errors = current

    def notify(self, text, kind="info"):
        """Geçici bildirim (birkaç saniye durum çubuğunda kalır)."""

        log.log(logging.ERROR if kind == "error" else logging.INFO, text)
        self.notice = (text, kind, dt.datetime.now() + dt.timedelta(seconds=NOTICE_SECONDS))
        self.render_status()

    def render_status(self):
        if not hasattr(self, "status_label"):
            return

        c = self.colors
        colors = {"ok": c["ok"], "warn": c["warn"], "error": c["error"], "info": c["accent"]}
        icons = {"ok": "✓", "warn": "⚠", "error": "✕", "info": "ℹ"}

        if self.notice and self.notice[2] > dt.datetime.now():
            text, kind, _ = self.notice
            self.status_label.config(text=f"{icons[kind]}  {text}"[:220], fg=colors[kind])
        elif self.errors:
            self.status_label.config(text=("⚠  " + "   |   ".join(self.errors))[:220], fg=c["warn"])
        else:
            self.status_label.config(text="●  Tüm sensörler çalışıyor", fg=c["ok"])

    # --- arka plan işleri -------------------------------------------------

    def run_background(self, func, on_success=None, on_error=None):
        """
        Yavaş işleri (pandas analizi, PDF) arayüzü dondurmadan çalıştırır.
        Callback'ler her zaman ana (Tk) thread'de çağrılır.
        """

        def worker():
            try:
                result = func()
            except Exception as error:
                if not isinstance(error, (AnalyticsError, SystemWatchError)):
                    log.exception("Arka plan işi başarısız")
                self._tasks.put((on_error, error))
            else:
                self._tasks.put((on_success, result))

        thread = threading.Thread(target=worker, daemon=True)
        self._threads = [t for t in self._threads if t.is_alive()] + [thread]
        thread.start()

    def _poll_tasks(self):
        while True:
            try:
                callback, value = self._tasks.get_nowait()
            except queue.Empty:
                break

            if callback is None:
                continue

            try:
                callback(value)
            except Exception:
                log.exception("Arka plan sonucu işlenemedi")

        if self.running:
            self.after(100, self._poll_tasks)

    # --- raporlar ---------------------------------------------------------

    def generate_report(self, range_key, automatic=False):
        if self.report_running:
            self.notify("Zaten hazırlanan bir rapor var, lütfen bekleyin.", "warn")
            return

        self.report_running = True
        self.flush_recorder()
        specs = self.gpu_specs
        suffix = " (otomatik)" if automatic else ""

        if not automatic:
            self.notify("PDF rapor hazırlanıyor...", "info")

        def done(path):
            self.report_running = False
            self.notify(f"PDF rapor oluşturuldu: {path.name}", "ok")
            self.refresh_page("reports")

        def failed(error):
            self.report_running = False
            self.notify(f"Rapor oluşturulamadı: {error}", "error")

        self.run_background(
            lambda: analytics.generate_pdf_report(range_key, gpu_specs=specs, title_suffix=suffix),
            done, failed,
        )

    def _check_report_schedule(self):
        if self.report_running or not analytics.is_report_due(self.settings):
            return

        range_key = analytics.REPORT_INTERVALS[self.settings["report_interval"]]

        # Başarısız olsa bile her dakika tekrar denememek için zamanı hemen güncelle
        self.settings["last_report_at"] = dt.datetime.now().isoformat(timespec="seconds")
        self.save_settings()
        self.refresh_page("reports")

        log.info("Otomatik rapor oluşturuluyor (%s)", range_key)
        self.generate_report(range_key, automatic=True)

    # --- GPU bilgisi ------------------------------------------------------

    def load_gpu_specs(self):
        if self.gpu_specs is not None or self._gpu_specs_loading:
            return

        self._gpu_specs_loading = True

        def done(specs):
            self._gpu_specs_loading = False
            self.gpu_specs = specs
            self.gpu_specs_error = None
            self.pages["settings"].render_gpu_specs()

        def failed(error):
            self._gpu_specs_loading = False
            self.gpu_specs_error = str(error)
            self.pages["settings"].render_gpu_specs()

        self.run_background(lambda: collect_gpu_specs(self.gpu), done, failed)

    # --- yardımcılar ------------------------------------------------------

    def save_settings(self):
        try:
            analytics.save_settings(self.settings)
        except AnalyticsError as error:
            self.notify(str(error), "error")

    def open(self, path):
        try:
            open_path(path)
        except (OSError, FileNotFoundError) as error:
            self.notify(f"Açılamadı: {error}", "error")

    def report_callback_exception(self, exc_type, exc_value, exc_traceback):
        """Tk callback'lerinde yakalanmamış hatalar için son savunma hattı."""

        log.error("Yakalanmamış hata", exc_info=(exc_type, exc_value, exc_traceback))

        try:
            messagebox.showerror(
                "SystemWatch - Beklenmeyen Hata",
                f"{exc_type.__name__}: {exc_value}\n\nAyrıntılar terminal çıktısında."
            )
        except tk.TclError:
            pass

    def shutdown(self, *_):
        """Güvenli çıkış: döngüyü durdurur, veriyi diske yazar, kaynakları kapatır."""

        if not self.running:
            return

        self.running = False
        log.info("SystemWatch kapatılıyor...")

        if self.update_job is not None:
            try:
                self.after_cancel(self.update_job)
            except tk.TclError:
                pass

        try:
            self.recorder.flush()
        except AnalyticsError as error:
            log.error("Son ölçümler kaydedilemedi: %s", error)

        # Yarım PDF bırakmamak için devam eden işlerin bitmesini kısa süre bekle
        for thread in self._threads:
            if thread.is_alive():
                log.info("Devam eden işlem bekleniyor...")
                thread.join(timeout=10)

        self.gpu.close()

        try:
            self.destroy()
        except tk.TclError:
            pass


def main():
    try:
        app = SystemWatchApp()
    except tk.TclError as error:
        sys.exit(f"Grafik arayüz başlatılamadı (ekran bulunamadı mı?): {error}")

    # Terminalde Ctrl+C: Tk ana döngüsü içinde güvenli kapanış tetikle
    signal.signal(signal.SIGINT, lambda *_: app.after(0, app.shutdown))

    try:
        app.mainloop()
    except KeyboardInterrupt:
        app.shutdown()


if __name__ == "__main__":
    main()
