import platform
import psutil
import datetime
import tkinter as tk
from tkinter import ttk
from matplotlib.figure import Figure
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg

def get_system_info():

    ram = psutil.virtual_memory()

    system = {
        "os_name": platform.system(),
        "os_version": platform.version(),
        "cpu_physical": psutil.cpu_count(logical=False),
        "cpu_logical": psutil.cpu_count(logical=True),
        "ram_total": round(ram.total / (1024 ** 3), 2)
    }

    return system

def get_cpu_info():
    physical = psutil.cpu_count(logical=False)
    logical = psutil.cpu_count(logical=True)
    usage = psutil.cpu_percent(interval=None)

    return {
        "physical": physical,
        "logical": logical,
        "usage": usage
    }

def get_ram_info():
    ram = psutil.virtual_memory()

    return {
        "total": round(ram.total / (1024 ** 3), 2),
        "used": round(ram.used / (1024 ** 3), 2),
        "available": round(ram.available / (1024 ** 3), 2),
        "usage": ram.percent
    }

def get_disk_info():
    disk = psutil.disk_usage("C:\\")

    return {
        "total": round(disk.total / (1024 ** 3), 2),
        "used": round(disk.used / (1024 ** 3), 2),
        "free": round(disk.free / (1024 ** 3), 2),
        "usage": disk.percent
    }

def get_uptime():

    boot_timestamp = psutil.boot_time()
    boot_time = datetime.datetime.fromtimestamp(boot_timestamp)
    uptime = datetime.datetime.now() - boot_time

    return {
        "uptime": str(uptime).split(".")[0]
    }

def get_all_system_data():

    data = {
        "system": get_system_info(),
        "cpu": get_cpu_info(),
        "ram": get_ram_info(),
        "disk": get_disk_info(),
        "uptime": get_uptime()
    }

    return data


root = tk.Tk()

style = ttk.Style()

style.theme_use("clam")

style.configure(
    "CPU.Horizontal.TProgressbar",
    troughcolor="#334155",
    background="#38BDF8"
)

style.configure(
    "RAM.Horizontal.TProgressbar",
    troughcolor="#334155",
    background="#A78BFA"
)

style.configure(
    "DISK.Horizontal.TProgressbar",
    troughcolor="#334155",
    background="#F59E0B"
)

root.title("SystemWatch")
root.geometry("1200x750")

root.configure(bg="#0F172A")

root.minsize(1000, 650)

sidebar = tk.Frame(
    root,
    bg="#172033",
    width=220
)

sidebar.pack(side="left", fill="y")

sidebar.pack_propagate(False)

logo = tk.Label(
    sidebar,
    text="SYSTEMWATCH",
    bg="#172033",
    fg="#38BDF8",
    font=("Segoe UI", 17, "bold")
)

logo.pack(pady=(30, 40))

menu_items = [
    "Dashboard",
    "Performance",
    "History",
    "Reports",
    "Settings"
]

for item in menu_items:

    button = tk.Button(
        sidebar,
        text=item,
        bg="#172033",
        fg="#CBD5E1",
        font=("Segoe UI", 11),
        relief="flat",
        anchor="w",
        padx=25,
        pady=12,
        activebackground="#263449",
        activeforeground="#38BDF8"
    )

    button.pack(fill="x")
    
    main_frame = tk.Frame(
    root,
    bg="#0F172A"
)

main_frame.pack(
    side="right",
    fill="both",
    expand=True
)

header = tk.Label(
    main_frame,
    text="System Overview",
    bg="#0F172A",
    fg="#F8FAFC",
    font=("Segoe UI", 24, "bold")
)

header.pack(
    anchor="w",
    padx=35,
    pady=(30, 5)
)

subtitle = tk.Label(
    main_frame,
    text="Real-time hardware monitoring and system performance",
    bg="#0F172A",
    fg="#94A3B8",
    font=("Segoe UI", 10)
)

subtitle.pack(
    anchor="w",
    padx=37,
    pady=(0, 25)
)

cards_frame = tk.Frame(
    main_frame,
    bg="#0F172A"
)

cards_frame.pack(
    fill="x",
    padx=35,
    pady=5
)
def create_card(parent, title, value, color="#38BDF8", style_name="CPU.Horizontal.TProgressbar"):

    card = tk.Frame(
        parent,
        bg="#1E293B",
        width=200,
        height=160
    )

    card.pack(side="left", padx=(0, 15))
    card.pack_propagate(False)

    title_label = tk.Label(
        card,
        text=title,
        bg="#1E293B",
        fg="#94A3B8",
        font=("Segoe UI", 10, "bold")
    )

    title_label.pack(anchor="w", padx=18, pady=(18, 8))

    value_label = tk.Label(
        card,
        text=value,
        bg="#1E293B",
        fg=color,
        font=("Segoe UI", 23, "bold")
    )

    value_label.pack(anchor="w", padx=18)

    detail_label = tk.Label(
        card,
        text="",
        bg="#1E293B",
        fg="#94A3B8",
        font=("Segoe UI", 9)
    )

    detail_label.pack(anchor="w", padx=18, pady=(5, 0))
    
    progress = ttk.Progressbar(
    card,
    orient="horizontal",
    length=160,
    mode="determinate",
    maximum=100,
    style = style_name
    )

    progress.pack(
    anchor="w",
    padx=18,
    pady=(12, 0)
    )

    return value_label, detail_label, progress

cpu_value, cpu_detail, cpu_bar = create_card(
    cards_frame, "CPU USAGE", "0%",
    "#38BDF8", "CPU.Horizontal.TProgressbar"
)

ram_value, ram_detail, ram_bar = create_card(
    cards_frame, "RAM USAGE", "0%",
    "#A78BFA", "RAM.Horizontal.TProgressbar"
)

gpu_value, gpu_detail, gpu_bar = create_card(
    cards_frame, "GPU USAGE", "N/A",
    "#2DD4BF", "CPU.Horizontal.TProgressbar"
)

disk_value, disk_detail, disk_bar = create_card(
    cards_frame, "DISK USAGE", "0%",
    "#F59E0B", "DISK.Horizontal.TProgressbar"
)
info_frame = tk.Frame(
    main_frame,
    bg="#1E293B"
)

info_frame.pack(
    fill="x",
    padx=35,
    pady=(25, 10)
)
info_title = tk.Label(
    info_frame,
    text="System Information",
    bg="#1E293B",
    fg="#F8FAFC",
    font=("Segoe UI", 14, "bold")
)

info_title.pack(anchor="w", padx=20, pady=(18, 12))
system_data = get_system_info()

info_text = tk.Label(
    info_frame,
    text=(
        f"Operating System: {system_data['os_name']}\n"
        f"OS Version: {system_data['os_version']}\n"
        f"CPU Cores: {system_data['cpu_physical']}\n"
        f"Logical Processors: {system_data['cpu_logical']}\n"
        f"Total RAM: {system_data['ram_total']} GB"
    ),
    bg="#1E293B",
    fg="#CBD5E1",
    font=("Segoe UI", 10),
    justify="left"
)

info_text.pack(anchor="w", padx=20, pady=(0, 13))

charts_frame = tk.Frame(
    main_frame,
    bg="#0F172A"
)

charts_frame.pack(
    fill="both",
    expand=True,
    padx=35,
    pady=15
)

fig = Figure(
    figsize=(9, 3.2),
    dpi=100,
    facecolor="#0F172A"
)

cpu_ax = fig.add_subplot(121)
ram_ax = fig.add_subplot(122)

cpu_ax.set_title("CPU Usage", color="white")
cpu_ax.set_ylim(0, 100)
cpu_ax.set_ylabel("Usage (%)", color="#CBD5E1")
cpu_ax.set_facecolor("#1E293B")
cpu_ax.tick_params(colors="#CBD5E1")
cpu_ax.grid(color="#475569", alpha=0.4)

ram_ax.set_title("RAM Usage", color="white")
ram_ax.set_ylim(0, 100)
ram_ax.set_ylabel("Usage (%)", color="#CBD5E1")
ram_ax.set_facecolor("#1E293B")
ram_ax.tick_params(colors="#CBD5E1")
ram_ax.grid(color="#475569", alpha=0.4)

cpu_line, = cpu_ax.plot(
    [],
    [],
    color="#38BDF8",
    linewidth=2
)

ram_line, = ram_ax.plot(
    [],
    [],
    color="#A78BFA",
    linewidth=2
)

canvas = FigureCanvasTkAgg(
    fig,
    master=charts_frame
)

canvas.draw()

canvas.get_tk_widget().pack(
    fill="both",
    expand=True
)

cpu_history = []
ram_history = []

def update_dashboard():

    data = get_all_system_data()

    cpu_usage = data["cpu"]["usage"]
    cpu_value.config(text=f"{cpu_usage}%")
    cpu_detail.config(
        text=f"{data['cpu']['physical']} Cores / "
             f"{data['cpu']['logical']} Threads"
    )
    cpu_bar["value"] = cpu_usage

    ram_usage = data["ram"]["usage"]
    ram_value.config(text=f"{ram_usage}%")
    ram_detail.config(
        text=f"{data['ram']['used']} GB / "
             f"{data['ram']['total']} GB"
    )
    ram_bar["value"] = ram_usage

    disk_usage = data["disk"]["usage"]
    disk_value.config(text=f"{disk_usage}%")
    disk_detail.config(
        text=f"{data['disk']['used']} GB / "
             f"{data['disk']['total']} GB"
    )
    disk_bar["value"] = disk_usage

    cpu_history.append(cpu_usage)
    ram_history.append(ram_usage)

    if len(cpu_history) > 60:
        cpu_history.pop(0)
        ram_history.pop(0)

    cpu_line.set_data(range(len(cpu_history)), cpu_history)
    ram_line.set_data(range(len(ram_history)), ram_history)

    cpu_ax.set_xlim(0, 60)
    ram_ax.set_xlim(0, 60)

    canvas.draw_idle()

    root.after(1000, update_dashboard)
    
update_dashboard()

root.mainloop()