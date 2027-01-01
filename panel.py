"""Read-only local desktop dashboard. No broker connection at import time."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import os
import sqlite3
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
OPS = ROOT.parent / "Ops"
TERMINAL = r"C:\Program Files\FTMO Global Markets MT5 Terminal\terminal64.exe"
MAGIC = 202611
SYMBOL = "XAUUSD"


def money(value):
    return f"{value:,.2f}".translate(str.maketrans(",.", ".,")) + " €"


def pnl(deals, now):
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    starts = [midnight, midnight - timedelta(days=now.weekday()), midnight.replace(day=1)]
    totals = [0.0] * 3
    for deal in deals:
        if deal.symbol != SYMBOL or deal.type not in (0, 1):
            continue
        for i, start in enumerate(starts):
            if start.timestamp() <= deal.time <= now.timestamp():
                totals[i] += deal.profit + deal.swap + deal.commission + deal.fee
    return totals


def system_state():
    # Report only process flags, never arguments or account identifiers.
    command = r"""
$ErrorActionPreference='Stop'
$t=@(Get-Process terminal64 -ErrorAction SilentlyContinue)
$ok=$t.Count -eq 1 -and $t[0].Path -eq $env:EXPECTED_TERMINAL -and $t[0].SessionId -eq (Get-Process -Id $PID).SessionId
$b=@(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" | Where-Object { $_.CommandLine -match '(?i)(^|[\s\\"])main\.py(["\s]|$)' })
@{terminal=$ok;bot=($b.Count -gt 0);task=[string](Get-ScheduledTask -TaskName 'FTMO Demo Bot').State} | ConvertTo-Json -Compress
"""
    ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    return json.loads(subprocess.check_output(
        [str(ps), "-NoProfile", "-NonInteractive", "-Command", command],
        env=dict(os.environ, EXPECTED_TERMINAL=TERMINAL), timeout=12,
        stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW))


def broker(api, model, now):
    if not api.initialize(TERMINAL, timeout=5000):
        raise RuntimeError("IPC")
    try:
        terminal = api.terminal_info()
        if not terminal or not terminal.connected or Path(terminal.path) != Path(TERMINAL).parent:
            raise RuntimeError("Terminal")
        account = api.account_info()
        if (not account or account.trade_mode != api.ACCOUNT_TRADE_MODE_DEMO
                or "ftmo" not in (account.server + account.company).lower() or account.currency != "EUR"):
            model["issues"].append("Cuenta FTMO DEMO en EUR sin confirmar. Datos ocultos.")
            return
        positions = api.positions_get(symbol=SYMBOL)
        orders = api.orders_get(symbol=SYMBOL)
        tick = api.symbol_info_tick(SYMBOL)
        start = min(now.replace(day=1), now - timedelta(days=now.weekday()))
        start = start.replace(hour=0, minute=0, second=0, microsecond=0)
        deals = api.history_deals_get(start.astimezone(timezone.utc), now.astimezone(timezone.utc))
        current = api.account_info()
        if not current or (current.login, current.server, current.trade_mode) != (
                account.login, account.server, account.trade_mode):
            raise RuntimeError("Cambio de cuenta")
        model.update(mt="FTMO DEMO conectada", balance=money(account.balance),
                     equity=money(account.equity), margin=money(account.margin_free))
        if not terminal.trade_allowed:
            model["issues"].append("Trading automático desactivado.")
        age = int(time.time() - tick.time) if tick else None
        if age is None or not 0 <= age <= 60:
            model["issues"].append("XAUUSD sin precio reciente. " + (
                "Último tick " + datetime.fromtimestamp(tick.time, now.tzinfo).strftime("%d/%m %H:%M:%S") if tick else ""))
        else:
            model["price"] = f"{tick.bid:.2f} / {tick.ask:.2f}"
        for name, items in (("positions", positions), ("orders", orders)):
            if items is None:
                model["issues"].append("Consulta incompleta de posiciones u órdenes.")
                continue
            model[name] = [
                (x.ticket, "Logan" if x.magic == MAGIC else "Otra",
                 {0:"BUY",1:"SELL",2:"BUY LIMIT",3:"SELL LIMIT",4:"BUY STOP",5:"SELL STOP",
                  6:"BUY STOP LIMIT",7:"SELL STOP LIMIT"}.get(x.type, str(x.type)),
                 f"{(x.volume if name == 'positions' else x.volume_current):.2f}",
                 f"{x.price_open:.2f}", f"{x.sl:.2f}" if x.sl else "—",
                 f"{x.tp:.2f}" if x.tp else "—", money(x.profit) if name == "positions" else "—")
                for x in items if x.symbol == SYMBOL]
        if deals is not None:
            model["returns"] = list(map(money, pnl(deals, now)))
        else:
            model["issues"].append("Historial FTMO no disponible.")
    finally:
        api.shutdown()


def history(path, zone):
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=.1)) as db:
        db.execute("PRAGMA query_only=ON")
        def local(value):
            return datetime.fromisoformat(value).replace(tzinfo=timezone.utc).astimezone(zone).strftime("%d/%m/%Y %H:%M")
        signals = [(local(t), mid, "Edición" if edit else "Nuevo", status)
                   for t, mid, edit, status in db.execute(
                       "SELECT received_at,message_id,edited,status FROM message_versions ORDER BY id DESC LIMIT 100")]
        issues = [f"{local(t)}   Mensaje {mid} · {status}" for t, mid, status in db.execute(
            "SELECT received_at,message_id,status FROM message_versions WHERE status IN ('blocked','uncertain') ORDER BY id DESC LIMIT 15")]
        issues += [f"{local(t)}   MT5 · código {code or 'sin confirmar'}" for t, code in db.execute(
            "SELECT submitted_at,retcode FROM broker_requests WHERE retcode IS NULL OR retcode NOT IN (10008,10009) ORDER BY id DESC LIMIT 15")]
        if db.execute("PRAGMA user_version").fetchone()[0] >= 3:
            issues += [f"{day}   Jornada sin cierre confirmado" for day, in db.execute(
                "SELECT day FROM trading_days WHERE completed=0 ORDER BY day DESC LIMIT 5")
                if day < datetime.now(zone).date().isoformat() or datetime.now(zone).hour >= 20]
        return signals, issues


def collect():
    zone = ZoneInfo("Europe/Madrid")
    now = datetime.now(zone)
    model = {"issues": [], "mt": "MT5 sin verificar", "bot": "Sin verificar",
             "source": "Sin historial operativo", "time": now.strftime("%d/%m/%Y   %H:%M:%S")}
    issues = model["issues"]
    if not (ROOT/"trading_bot_session.session").is_file():
        issues.append("Falta la sesión de Telegram.")
    try:
        state = system_state()
        model["bot"] = "main.py activo" if state["bot"] else "Detenido"
        model["task"] = {"Disabled":"Deshabilitada","Ready":"Preparada","Running":"En ejecución"}.get(state["task"],state["task"])
        if state["terminal"]:
            import MetaTrader5
            broker(MetaTrader5, model, now)
        else:
            issues.append("No se detecta un único terminal FTMO abierto en esta sesión.")
    except Exception as exc:
        issues.append("Consulta de Windows o MT5 no disponible · "+type(exc).__name__)
    try:
        status = json.loads((OPS/"status.json").read_text(encoding="utf8"))
        stamp = datetime.fromisoformat(status["time"])
        model["disk"] = f"{status['free_GiB']} GiB libres"
        model["monitor"] = stamp.strftime("%d/%m %H:%M")
        if (now-stamp).total_seconds() > 1800:
            issues.append("Monitor sin actualizar durante más de 30 minutos.")
        issues.extend("Monitor · "+w for w in status["warnings"])
    except (OSError, ValueError, KeyError, TypeError):
        issues.append("Sin informe del monitor.")
    copies = sorted((OPS/"copies").glob("????-??-??.db"), reverse=True)
    model["copies"] = str(len(copies)) + (" · última "+copies[0].stem if copies else " · sin copias")
    db = ROOT/"data/trading_bot.db"
    for path in [db, *copies[:1]]:
        if not path.is_file():
            continue
        try:
            model["signals"], past = history(path, zone)
            model["source"] = "SQLite local" if path == db else "Copia "+path.stem
            issues.extend(past)
            break
        except (sqlite3.Error, ValueError):
            issues.append("Historial bloqueado o no disponible · "+path.name)
    return model



def desktop(check=False):
    import tkinter as tk
    from tkinter import ttk
    from concurrent.futures import ThreadPoolExecutor

    root = tk.Tk()
    if check:
        root.withdraw()
    root.title("Logan Gold   /   Supervisión local")
    root.geometry(f"{min(1140,root.winfo_screenwidth()-40)}x{min(760,root.winfo_screenheight()-90)}")
    root.minsize(800, 550)
    bg, card, text, muted, gold = "#101820", "#1a2733", "#f0f5fb", "#afc0cf", "#f5c46c"
    root.configure(bg=bg)
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure("Treeview", background=card, fieldbackground=card, foreground=text,
                    borderwidth=0, rowheight=31, font=("Segoe UI", 10))
    style.configure("Treeview.Heading", foreground=muted, background="#233545",
                    font=("Segoe UI", 10, "bold"), relief="flat")
    style.configure("TNotebook", background=bg, borderwidth=0)
    style.configure("TNotebook.Tab", padding=(14,8), background=bg, foreground=muted)
    style.map("TNotebook.Tab", background=[("selected",card)], foreground=[("selected",gold)])

    def label(parent, title, size=10, color=text, bold=False):
        return tk.Label(parent, text=title, bg=parent["bg"], fg=color,
                        font=("Segoe UI",size,"bold" if bold else "normal"), anchor="w")

    def row():
        f=tk.Frame(root,bg=bg)
        f.pack(fill="x",padx=18,pady=4)
        return f

    top = row()
    label(top,"LOGAN  /  GOLD",16,gold,True).pack(side="left")
    label(top,"    XAUUSD    ·    SOLO LECTURA",10,muted).pack(side="left")
    stamp=label(top,"Consultando…",9,muted)
    stamp.pack(side="right")
    status=label(row(),"",11,text,True)
    status.pack(fill="x")
    fields={}
    for titles in [[("balance","Balance"),("equity","Equity"),("margin","Margen libre"),("price","Bid / Ask")],
                   [("day","Hoy"),("week","Semana"),("month","Mes"),("bot","Proceso del bot")]]:
        strip=row()
        for i,(key,title) in enumerate(titles):
            strip.columnconfigure(i,weight=1,uniform="tiles")
            tile=tk.Frame(strip,bg=card,padx=12,pady=6)
            tile.grid(row=0,column=i,sticky="ew",padx=(0,5))
            label(tile,title,10,muted).pack(fill="x")
            fields[key]=label(tile,"—",14,text,True)
            fields[key].pack(fill="x")
    label(row(),"Resultados de XAUUSD de toda la cuenta · operaciones contabilizadas con costes asociados · hora de Madrid",9,muted).pack(fill="x")
    warn=label(row(),"",10,gold)
    warn.pack(fill="x")
    footer=row()
    summary=label(footer,"",9,muted)
    summary.pack(side="left")
    refresh=tk.Button(footer,text="Actualizar",bg=gold,fg=bg,relief="flat",padx=12)
    refresh.pack(side="right")
    book=ttk.Notebook(root)
    book.pack(fill="both",expand=True,padx=18,pady=(4,14))
    tables={}
    columns=["Ticket","Origen","Tipo","Lotes","Entrada","SL","TP","Flotante"]
    for key, title, headers in [
        ("positions","Posiciones",columns),("orders","Pendientes",columns[:-1]),
        ("signals","Señales",["Recepción local","Mensaje","Tipo","Estado"]),
        ("issues","Incidencias",["Estado actual e historial de SQLite"]),
        ("system","Sistema",["Servicio","Estado"])]:
        pane=tk.Frame(book,bg=card)
        book.add(pane,text=title)
        tree=ttk.Treeview(pane,columns=headers,show="headings",height=4)
        scroll=ttk.Scrollbar(pane,command=tree.yview)
        scroll.pack(side="right",fill="y")
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(fill="both",expand=True)
        for h in headers:
            tree.heading(h,text=h,anchor="w")
            tree.column(h,width=120 if h in ("Ticket","Tipo") else 82,minwidth=60)
        tables[key]=(pane,tree,title)

    def render(m):
        stamp.configure(text=m["time"]+"  Madrid")
        status.configure(text=m["mt"]+"     /     L–V   08:00 – 20:00     /     Tarea: "+m.get("task","—"))
        m.update(zip(("day","week","month"),m.get("returns",[])))
        for k,widget in fields.items():
            widget.configure(text=m.get(k,"—"))
        warn.configure(text=("   •   ".join(m["issues"][:2]) or "Sin incidencias registradas"))
        summary.configure(text=f"Historial: {m['source']}     ·     Copias: {m['copies']}     ·     {m.get('disk','—')}")
        m["system"]=[("Monitor",m.get("monitor","—")),("Espacio",m.get("disk","—")),
                     ("Copias SQLite",m["copies"]),("Origen del historial",m["source"]),
                     ("Consulta","Cada 30 segundos"),("Horario previsto","Lunes a viernes · 08:00 a 20:00")]
        m["issues"]=[(msg,) for msg in m["issues"]]
        for k,(pane,tree,title) in tables.items():
            tree.delete(*tree.get_children())
            rows=m.get(k)
            count="—" if rows is None else str(len(rows))
            book.tab(pane,text=title+("  "+count if k!="system" else ""))
            for values in rows or []:
                tree.insert("", "end", values=values if k!="orders" else values[:-1])
            if not rows:
                tree.insert("", "end", values=("Sin datos" if rows is None else "Sin registros",))

    if check:
        model=collect()
        render(model)
        root.update_idletasks()
        print(model["mt"],model["bot"],model["source"],model["copies"],len(model["issues"]))
        root.destroy()
        return
    worker=ThreadPoolExecutor(max_workers=1)
    timer=None
    def update():
        nonlocal timer
        if timer:
            root.after_cancel(timer)
        refresh.configure(state="disabled")
        future=worker.submit(collect)
        def poll():
            nonlocal timer
            if not future.done():
                root.after(200,poll)
                return
            try:
                render(future.result())
            except Exception:
                stamp.configure(text="Error · datos sin actualizar",fg=gold)
            refresh.configure(state="normal")
            timer=root.after(30000,update)
        poll()
    refresh.configure(command=update)
    update()
    root.mainloop()
    worker.shutdown(wait=False)


if __name__ == "__main__":
    desktop("--check" in sys.argv)
