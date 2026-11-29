import os
import sys
import socket
import threading
import subprocess
import random

HOST_BIND = "0.0.0.0"
PORT_CLUB = 25565
PORT_HUB  = 25566

# ==============================================================================
# DETECCIÓN DE IP VIRTUAL (RADMIN VPN / HAMACHI / LAN) Y CONFIGURACIÓN DEL JUEGO
# ==============================================================================
def get_game_dir():
    # Funciona tanto ejecutando el .py como compilado con PyInstaller (--onefile)
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))

def detect_vpn_ips():
    radmin_ips = []
    other_ips = []
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if ip.startswith("127."):
                continue
            if ip.startswith("26.") or ip.startswith("25."):  # 26.x = Radmin VPN, 25.x = Hamachi
                if ip not in radmin_ips:
                    radmin_ips.append(ip)
            else:
                if ip not in other_ips:
                    other_ips.append(ip)
    except Exception:
        pass
    return radmin_ips, other_ips

def write_server_ini(game_dir, target_ip):
    data_dir = os.path.join(game_dir, "Data")
    if not os.path.isdir(data_dir):
        print(f"[!] ADVERTENCIA: No se encontró la carpeta 'Data' en {game_dir}")
        print("    Asegurate de colocar este programa en la carpeta raíz del juego (junto a Game.exe).")
        return False
    ini_path = os.path.join(data_dir, "serverinfo.ini")
    with open(ini_path, "w", encoding="utf-8") as f:
        f.write(f"HOST = {target_ip}\n")
        f.write(f"PORT = {PORT_CLUB}\n")
    print(f"[OK] Archivo configurado: {ini_path} -> HOST = {target_ip}")
    return True

def launch_game(game_dir):
    for exe_name in ["Game.exe", "Pokemon Anil.exe", "Pokémon Añil.exe"]:
        exe_path = os.path.join(game_dir, exe_name)
        if os.path.isfile(exe_path):
            print(f"[OK] Iniciando {exe_name}...")
            subprocess.Popen([exe_path], cwd=game_dir)
            return
    print("[i] No se detectó Game.exe automáticamente. Abrí el juego manualmente.")

# ==============================================================================
# PROTOCOLO DE RED (CSV CON ESCAPE - COMPATIBLE CON CABLE CLUB / AÑIL)
# ==============================================================================
def parse_record(line):
    fields = []
    field = []
    escape = False
    for ch in line:
        if ch == "," and not escape:
            fields.append("".join(field))
            field = []
        elif ch == "\\" and not escape:
            escape = True
        else:
            field.append(ch)
            escape = False
    fields.append("".join(field))
    return fields

def build_record(fields):
    escaped = [str(f).replace("\\", "\\\\").replace(",", "\\,") for f in fields]
    return (",".join(escaped) + "\n").encode("utf-8")

# --- SERVIDOR CABLE CLUB (PUERTO 25565: COMBATES E INTERCAMBIOS) ---
rooms_lock = threading.Lock()
rooms = {}

def relay_loop(me, partner):
    sock = me["sock"]
    p_sock = partner["sock"]
    buf = b""
    try:
        while True:
            data = sock.recv(4096)
            if not data:
                break
            buf += data
            while b"\n" in buf:
                line_bytes, buf = buf.split(b"\n", 1)
                if not line_bytes:
                    continue
                p_sock.sendall(line_bytes + b"\n")
                fields = parse_record(line_bytes.decode("utf-8", errors="replace"))
                if fields and fields[0] == "disconnect":
                    return
    except Exception:
        pass
    finally:
        try:
            p_sock.sendall(build_record(["disconnect", "peer disconnected"]))
        except Exception:
            pass
        try:
            sock.close()
        except Exception:
            pass

def handle_club_client(sock, addr):
    buf = b""
    group_id = None
    me = None
    try:
        while b"\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                sock.close()
                return
            buf += chunk

        line_bytes, rest = buf.split(b"\n", 1)
        fields = parse_record(line_bytes.decode("utf-8", errors="replace"))
        if len(fields) < 8 or fields[0] != "find":
            sock.close()
            return

        group_id = fields[2]
        found_payload = [fields[3], fields[5], fields[6], fields[7]] + fields[8:] + ["0"]

        with rooms_lock:
            room = rooms.setdefault(group_id, [])
            if len(room) >= 2:
                sock.sendall(build_record(["disconnect", "group full"]))
                sock.close()
                return
            me = {"sock": sock, "payload": found_payload, "ready": threading.Event(), "partner": None}
            room.append(me)

            if len(room) == 2:
                p0, p1 = room[0], room[1]
                p0["partner"] = p1
                p1["partner"] = p0
                del rooms[group_id]

                p0["sock"].sendall(build_record(["found", "0"] + p1["payload"]))
                p1["sock"].sendall(build_record(["found", "1"] + p0["payload"]))
                p0["ready"].set()
                p1["ready"].set()
                print(f"[SALA {group_id}] ¡Jugadores emparejados! Combate/Intercambio listo.")

        me["ready"].wait()
        if rest:
            me["partner"]["sock"].sendall(rest)
        relay_loop(me, me["partner"])

    except Exception as e:
        print(f"[Error Red] {addr}: {e}")
    finally:
        if group_id and me:
            with rooms_lock:
                if group_id in rooms and me in rooms[group_id]:
                    rooms[group_id].remove(me)
                    if not rooms[group_id]:
                        del rooms[group_id]

# --- SERVIDOR PLAZA ONLINE (PUERTO 25566: HUB) ---
hub_lock = threading.Lock()
hub_clients = {}
next_sid = 1

def hub_broadcast(shard, msg_bytes, exclude_sid=None):
    with hub_lock:
        targets = [c["sock"] for sid, c in hub_clients.items() if c["shard"] == shard and sid != exclude_sid]
    for s in targets:
        try:
            s.sendall(msg_bytes)
        except Exception:
            pass

def handle_hub_client(sock, addr):
    global next_sid
    buf = b""
    sid = None
    try:
        while True:
            data = sock.recv(4096)
            if not data:
                break
            buf += data
            while b"\n" in buf:
                line_bytes, buf = buf.split(b"\n", 1)
                if not line_bytes:
                    continue
                f = parse_record(line_bytes.decode("utf-8", errors="replace"))
                if not f:
                    continue
                cmd = f[0]
                if cmd == "hello" and len(f) >= 5:
                    with hub_lock:
                        sid = next_sid
                        next_sid += 1
                        pid, name, shard, charset = f[1], f[2][:24], f[3], f[4]
                        hub_clients[sid] = {
                            "sock": sock, "pid": pid, "name": name,
                            "shard": shard, "charset": charset, "x": 16, "y": 15, "dir": 2
                        }
                        existing = [(osid, c) for osid, c in hub_clients.items() if osid != sid and c["shard"] == shard]
                    sock.sendall(build_record(["welcome", sid]))
                    for osid, c in existing:
                        sock.sendall(build_record(["spawn", osid, c["pid"], c["name"], c["charset"], c["x"], c["y"], c["dir"]]))
                    hub_broadcast(shard, build_record(["spawn", sid, pid, name, charset, 16, 15, 2]), exclude_sid=sid)
                elif cmd == "pos" and sid and len(f) >= 6:
                    with hub_lock:
                        if sid in hub_clients:
                            hub_clients[sid].update({"x": f[1], "y": f[2], "dir": f[3], "charset": f[4]})
                    speed = f[5] if len(f) > 5 else "4"
                    hub_broadcast(hub_clients[sid]["shard"], build_record(["move", sid, f[1], f[2], f[3], f[4], speed]), exclude_sid=sid)
                elif cmd == "chat" and sid and len(f) >= 2:
                    with hub_lock:
                        c = hub_clients.get(sid)
                    if c:
                        hub_broadcast(c["shard"], build_record(["chat", sid, c["name"], f[1][:100]]))
                elif cmd == "challenge" and sid and len(f) >= 2:
                    target_sid = int(f[1])
                    with hub_lock:
                        target = hub_clients.get(target_sid)
                        me_name = hub_clients.get(sid, {}).get("name", "Jugador")
                    if target:
                        target["sock"].sendall(build_record(["challenged", sid, me_name]))
                elif cmd == "accept" and sid and len(f) >= 2:
                    challenger_sid = int(f[1])
                    code = random.randint(100000, 99999999)
                    with hub_lock:
                        challenger = hub_clients.get(challenger_sid)
                    if challenger:
                        msg = build_record(["match", code])
                        challenger["sock"].sendall(msg)
                        sock.sendall(msg)
                elif cmd == "decline" and sid and len(f) >= 2:
                    challenger_sid = int(f[1])
                    with hub_lock:
                        challenger = hub_clients.get(challenger_sid)
                    if challenger:
                        challenger["sock"].sendall(build_record(["declined"]))
                elif cmd == "bye":
                    return
    except Exception:
        pass
    finally:
        if sid:
            with hub_lock:
                c = hub_clients.pop(sid, None)
            if c:
                hub_broadcast(c["shard"], build_record(["despawn", sid]))
        try:
            sock.close()
        except Exception:
            pass

def start_listener(port, handler):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((HOST_BIND, port))
    srv.listen(32)
    while True:
        client_sock, addr = srv.accept()
        threading.Thread(target=handler, args=(client_sock, addr), daemon=True).start()

# ==============================================================================
# MENÚ INTERACTIVO DE INICIO
# ==============================================================================
def main():
    game_dir = get_game_dir()
    vpn_ips, lan_ips = detect_vpn_ips()

    print("==========================================================")
    print("       POKEMON ANIL - CONEXION ONLINE P2P (RADMIN VPN)    ")
    print("==========================================================")
    if vpn_ips:
        print(f"  Tu IP de Radmin/Hamachi detectada : {vpn_ips[0]}")
    else:
        print("  [!] No se detectó red Radmin VPN (26.x.x.x) activa.")
    if lan_ips:
        print(f"  Tu IP local (LAN)                 : {lan_ips[0]}")
    print("==========================================================\n")
    print("Elegi tu rol para esta sesion:")
    print("  [1] ANFITRION (Host) -> Crea el servidor en tu PC y abre el juego")
    print("  [2] INVITADO (Cliente) -> Se conecta a la IP de Radmin de tu amigo\n")

    choice = input("Opcion (1 o 2): ").strip()

    if choice == "1":
        write_server_ini(game_dir, "127.0.0.1")
        threading.Thread(target=start_listener, args=(PORT_CLUB, handle_club_client), daemon=True).start()
        threading.Thread(target=start_listener, args=(PORT_HUB, handle_hub_client), daemon=True).start()
        print("\n----------------------------------------------------------")
        if vpn_ips:
            print(f"  PASALE ESTA IP A TU AMIGO:  {vpn_ips[0]}")
        else:
            print("  Abrí Radmin VPN y pasale tu IP (26.x.x.x) a tu amigo.")
        print("----------------------------------------------------------\n")
        launch_game(game_dir)
        input("Servidor P2P activo. NO cierres esta ventana mientras juegan.\nPresiona ENTER para apagar el servidor...\n")

    elif choice == "2":
        host_ip = input("\nIngresa la IP de Radmin VPN del Anfitrion (ej. 26.142.88.10): ").strip()
        if not host_ip:
            print("IP inválida.")
            input("Presiona ENTER para salir...")
            return
        write_server_ini(game_dir, host_ip)
        launch_game(game_dir)
        print("\nListo. Ya podes cerrar esta ventana o minimizarla.")
        input("Presiona ENTER para salir...")
    else:
        print("Opcion no valida.")

if __name__ == "__main__":
    main()