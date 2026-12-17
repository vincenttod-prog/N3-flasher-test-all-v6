import os
import sys
import json
import time
import socket
import struct
import threading
import subprocess
import numpy as np
import cv2
import mss
import customtkinter as ctk
import usb.core
import usb.util
import usb.backend.libusb1

def get_resource_path(relative_path: str) -> str:
    base_path = getattr(sys, "_MEIPASS", os.path.abspath("."))
    return os.path.join(base_path, relative_path)

def get_app_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.abspath(".")

BIN_DIR = get_resource_path("bin")
PAYLOAD_ARM64 = get_resource_path(os.path.join("payload", "arm64"))
PAYLOAD_ROOT = get_resource_path(os.path.join("payload", "root_scripts"))

ADB_EXE = os.path.join(BIN_DIR, "adb.exe")
LIBUSB_DLL = os.path.join(BIN_DIR, "libusb-1.0.dll")
WDI_EXE = os.path.join(BIN_DIR, "wdi-simple.exe")
FFMPEG_EXE = os.path.join(BIN_DIR, "ffmpeg.exe")
FFPLAY_EXE = os.path.join(BIN_DIR, "ffplay.exe")

CONFIG_FILE = os.path.join(get_app_dir(), "n3_presets.json")

DJI_VID = 0x2CA3
TARGET_BOARD = "e3t_zv300"
TARGET_FW = "01.00.0900"
REMOTE_TMP_DIR = "/data/local/tmp/odji"

FREQ_TABLE = {
    "Raceband (R)": [5658, 5695, 5732, 5769, 5806, 5843, 5880, 5917],
    "FatShark (F)": [5740, 5760, 5780, 5800, 5820, 5840, 5860, 5880],
    "Band E":       [5705, 5685, 5665, 5645, 5885, 5905, 5925, 5945],
    "Band B":       [5733, 5752, 5771, 5790, 5809, 5828, 5847, 5866],
    "Band A":       [5865, 5845, 5825, 5805, 5785, 5765, 5745, 5725],
}

BAND_CODES = {
    "Raceband (R)": "R",
    "FatShark (F)": "F",
    "Band E": "E",
    "Band B": "B",
    "Band A": "A",
}

THEME_MODES = {
    "Standard HUD (Akku + Signal + Kanal)": "STANDARD",
    "Race Minimal (Nur Kanal + dB)": "MINIMAL",
    "Clean View (Brillen-OSD komplett aus)": "CLEAN",
    "Amber Retro HUD": "AMBER",
    "Cyan Modern HUD": "CYAN",
}

ASPECT_MODES = {
    "16:9 Full Stretch (Vollbild)": "16_9",
    "4:3 Original (Runde Kreise / Balken)": "4_3",
    "14:9 Hybrid-Stretch": "14_9",
}

VIDEO_PROFILES = {
    "Tinywhoop Low-Latency (NTSC 60Hz)": "NTSC_FAST",
    "Freestyle Diversity (Auto NTSC/PAL)": "AUTO_MRC",
}

class N3StudioBackend:
    def __init__(self, log_cb, status_cb, battery_cb, imu_cb):
        self.log = log_cb
        self.set_status = status_cb
        self.set_battery = battery_cb
        self.set_imu_display = imu_cb

        self.analog_running = False
        self.watchdog_active = False
        self.spectator_running = False
        self.pc_stream_running = False
        self.headtrack_running = False

        self.imu_offset = [0.0, 0.0, 0.0]
        self.imu_raw = [0.0, 0.0, 0.0]

    def _run_cmd(self, cmd_list, timeout=15):
        startupinfo = None
        if os.name == "nt":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        try:
            res = subprocess.run(
                cmd_list,
                capture_output=True,
                text=True,
                timeout=timeout,
                startupinfo=startupinfo
            )
            return res.returncode, res.stdout.strip(), res.stderr.strip()
        except Exception as e:
            return -1, "", str(e)

    def _popen_hidden(self, cmd_list, stdin=None, stdout=None, stderr=None):
        startupinfo = None
        if os.name == "nt":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        return subprocess.Popen(
            cmd_list,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            startupinfo=startupinfo
        )

    def adb(self, *args, timeout=15):
        return self._run_cmd([ADB_EXE, *args], timeout=timeout)

    def ensure_usb_and_adb(self, require_root=True):
        self.log("[USB] Prüfe Verbindung zur DJI Goggles N3 (VID 0x2CA3)...")
        backend = usb.backend.libusb1.get_backend(find_library=lambda x: LIBUSB_DLL)
        dev = usb.core.find(idVendor=DJI_VID, backend=backend)

        if dev is None and os.path.exists(WDI_EXE):
            self.log("[TREIBER] Installiere WinUSB-Treiber für VID 0x2CA3...")
            self._run_cmd([WDI_EXE, "--vid", "0x2CA3", "--type", "0", "--name", "DJI Goggles N3 (WinUSB)"], timeout=45)
            time.sleep(2)
            dev = usb.core.find(idVendor=DJI_VID, backend=backend)

        if dev is None:
            self.log("[FEHLER] DJI Goggles N3 nicht per USB-C erkannt! Bitte einschalten & anstecken.")
            return False

        self.adb("start-server")
        _, out, _ = self.adb("devices")
        if "\tdevice" not in out:
            self.log("[ROOT] Starte OpenDJI / DUML Temp-Root...")
            if os.path.exists(PAYLOAD_ROOT):
                for fname in os.listdir(PAYLOAD_ROOT):
                    if "root" in fname.lower() and fname.endswith(".py"):
                        self._run_cmd([sys.executable, os.path.join(PAYLOAD_ROOT, fname)], timeout=25)
                        break
            time.sleep(3)

        if require_root:
            self.adb("root")
            time.sleep(1)
            _, uid_out, _ = self.adb("shell", "id")
            if "uid=0(root)" not in uid_out:
                self.log(f"[FEHLER] Root-Zugriff fehlgeschlagen: {uid_out}")
                return False
            self.log("[ROOT] Temporärer Root aktiv (uid=0).")

        return True

    def verify_n3_identity(self):
        _, board, _ = self.adb("shell", "getprop ro.product.board")
        _, hw, _ = self.adb("shell", "getprop ro.hardware")
        _, fw, _ = self.adb("shell", "getprop ro.build.display.id")
        _, dji_ver, _ = self.adb("shell", "getprop dji.build.version")

        detected_board = board or hw
        detected_fw = dji_ver or fw
        self.log(f"[CHECK] Board: '{detected_board}' | FW: '{detected_fw}'")

        if TARGET_BOARD not in detected_board:
            self.log(f"[ABBRUCH] Falsches Gerät ({detected_board}), erwartet {TARGET_BOARD}.")
            return False
        if TARGET_FW not in detected_fw:
            self.log(f"[ABBRUCH] Falsche Firmware ({detected_fw}), benötigt {TARGET_FW}.")
            return False
        return True

    def start_analog_ram_only(self, preset: dict):
        if not self.ensure_usb_and_adb(require_root=True):
            return False
        if not self.verify_n3_identity():
            return False

        band_code = BAND_CODES[preset["band"]]
        channel = int(preset["channel"])
        freq_mhz = FREQ_TABLE[preset["band"]][channel - 1]
        theme_code = THEME_MODES[preset["theme"]]
        aspect_code = ASPECT_MODES[preset["aspect"]]
        profile_code = VIDEO_PROFILES[preset["profile"]]

        brightness = int(preset["brightness"])
        contrast = int(preset["contrast"])
        saturation = int(preset["saturation"])

        self.adb("shell", f"rm -rf {REMOTE_TMP_DIR} && mkdir -p {REMOTE_TMP_DIR}")

        if not os.path.exists(PAYLOAD_ARM64) or not os.listdir(PAYLOAD_ARM64):
            self.log("[FEHLER] ARM64-Payload fehlt!")
            return False

        for f in os.listdir(PAYLOAD_ARM64):
            local_f = os.path.join(PAYLOAD_ARM64, f)
            if os.path.isfile(local_f):
                self.adb("push", local_f, f"{REMOTE_TMP_DIR}/{f}")

        conf_lines = (
            f"BAND={band_code}\nCHANNEL={channel}\nFREQ_MHZ={freq_mhz}\n"
            f"THEME={theme_code}\nASPECT={aspect_code}\nPROFILE={profile_code}\n"
            f"BRIGHTNESS={brightness}\nCONTRAST={contrast}\nSATURATION={saturation}\n"
        )
        if theme_code == "CLEAN":
            self.adb("shell", f"touch {REMOTE_TMP_DIR}/NO_HUD")

        self.adb("shell", f"printf '{conf_lines}' > {REMOTE_TMP_DIR}/odji_preset.conf")
        self.adb("shell", f"chmod -R 755 {REMOTE_TMP_DIR}")

        env_exports = (
            f"export ODJI_BAND={band_code} ODJI_CH={channel} ODJI_FREQ={freq_mhz} "
            f"ODJI_THEME={theme_code} ODJI_ASPECT={aspect_code} ODJI_PROFILE={profile_code} "
            f"ODJI_BRIGHT={brightness} ODJI_CONTRAST={contrast} ODJI_SAT={saturation}"
        )
        start_cmd = (
            f"cd {REMOTE_TMP_DIR} && {env_exports} && "
            f"nohup ./s2_sdr_daemon --freq {freq_mhz} --band {band_code} --channel {channel} >/dev/null 2>&1 & "
            f"sleep 1 && "
            f"setprop wrap.dji_glasses 'LD_PRELOAD={REMOTE_TMP_DIR}/libodji_loader.so' && "
            f"killall dji_glasses"
        )
        self.adb("shell", start_cmd)
        time.sleep(3)

        _, sdr_pid, _ = self.adb("shell", "pidof s2_sdr_daemon")
        _, ui_pid, _ = self.adb("shell", "pidof dji_glasses")

        if sdr_pid and ui_pid:
            self.log(f"[ERFOLG] Analog aktiv: {band_code}{channel} ({freq_mhz} MHz) | Aspect: {aspect_code}")
            self.analog_running = True
            self.start_watchdog()
            return True

        self.log("[WARNUNG] Prozess-Check fehlgeschlagen – stelle O4 wieder her...")
        self.stop_and_restore_o4()
        return False

    def live_update_tuning_and_channel(self, preset: dict):
        if not self.analog_running:
            self.log("[INFO] Einstellungen gespeichert (werden beim nächsten Start aktiv).")
            return

        band_code = BAND_CODES[preset["band"]]
        channel = int(preset["channel"])
        freq_mhz = FREQ_TABLE[preset["band"]][channel - 1]
        theme_code = THEME_MODES[preset["theme"]]
        aspect_code = ASPECT_MODES[preset["aspect"]]
        brightness = int(preset["brightness"])
        contrast = int(preset["contrast"])
        saturation = int(preset["saturation"])

        self.log(f"[LIVE] Aktualisiere auf {band_code}{channel} ({freq_mhz} MHz) | Bild: {aspect_code}...")
        conf_lines = (
            f"BAND={band_code}\nCHANNEL={channel}\nFREQ_MHZ={freq_mhz}\n"
            f"THEME={theme_code}\nASPECT={aspect_code}\n"
            f"BRIGHTNESS={brightness}\nCONTRAST={contrast}\nSATURATION={saturation}\n"
        )
        cmd = (
            f"printf '{conf_lines}' > {REMOTE_TMP_DIR}/odji_preset.conf && "
            f"killall -9 s2_sdr_daemon 2>/dev/null ; "
            f"cd {REMOTE_TMP_DIR} && export ODJI_BAND={band_code} ODJI_CH={channel} ODJI_FREQ={freq_mhz} "
            f"ODJI_THEME={theme_code} ODJI_ASPECT={aspect_code} ODJI_BRIGHT={brightness} ODJI_CONTRAST={contrast} ODJI_SAT={saturation} && "
            f"nohup ./s2_sdr_daemon --freq {freq_mhz} --band {band_code} --channel {channel} >/dev/null 2>&1 &"
        )
        self.adb("shell", cmd)
        self.set_status(f"ANALOG AKTIV ({band_code}{channel} • {freq_mhz} MHz)", "#2ecc71")

    def download_dvr_files(self):
        _, out, _ = self.adb("devices")
        if "\tdevice" not in out:
            self.log("[DVR] Bitte zuerst Brille per USB-C verbinden.")
            return
        target_dir = os.path.join(get_app_dir(), "N3_DVR_Downloads")
        os.makedirs(target_dir, exist_ok=True)
        for p in ["/storage/sdcard0/DCIM/DJI_001", "/mnt/media_rw/sdcard0/DCIM/DJI_001", "/sdcard/DCIM/DJI_001"]:
            _, ls_out, _ = self.adb("shell", f"ls {p} 2>/dev/null")
            if ls_out:
                self.log(f"[DVR] Lade Videos herunter nach '{target_dir}'...")
                self.adb("pull", p, target_dir, timeout=120)
                self.log("[DVR] Download fertig!")
                return
        self.log("[DVR] Keine Aufnahmen auf der SD-Karte gefunden.")

    def start_spectator_stream(self, fps=60, bitrate_mbps=8):
        if self.spectator_running:
            return
        if not self.ensure_usb_and_adb(require_root=False):
            return

        self.spectator_running = True
        self.log(f"[STREAM -> PC] Starte {fps}-FPS Live-Bild von der Goggles N3...")

        def _stream_worker():
            try:
                if os.path.exists(FFPLAY_EXE):
                    self.log("[STREAM -> PC] Öffne Hardware-beschleunigtes Low-Latency-Fenster (ffplay)...")
                    adb_proc = self._popen_hidden(
                        [ADB_EXE, "exec-out", "screenrecord", "--output-format=h264", f"--bit-rate={bitrate_mbps*1000000}", "-"],
                        stdout=subprocess.PIPE
                    )
                    ffplay_proc = self._popen_hidden(
                        [
                            FFPLAY_EXE, "-fflags", "nobuffer", "-flags", "low_delay",
                            "-framedrop", "-strict", "experimental",
                            "-window_title", "N3 Live Spectator View (ESC zum Schließen)",
                            "-x", "1280", "-y", "720", "-i", "pipe:0"
                        ],
                        stdin=adb_proc.stdout
                    )
                    ffplay_proc.wait()
                    adb_proc.terminate()
                else:
                    self.log("[STREAM -> PC] Starte OpenCV Live-Viewer...")
                    adb_proc = self._popen_hidden(
                        [ADB_EXE, "exec-out", "screenrecord", "--output-format=h264", f"--bit-rate={bitrate_mbps*1000000}", "-"],
                        stdout=subprocess.PIPE
                    )
                    ffmpeg_proc = self._popen_hidden(
                        [FFMPEG_EXE, "-fflags", "nobuffer", "-i", "pipe:0", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", "1280x720", "pipe:1"],
                        stdin=adb_proc.stdout,
                        stdout=subprocess.PIPE
                    )
                    frame_bytes = 1280 * 720 * 3
                    while self.spectator_running:
                        raw = ffmpeg_proc.stdout.read(frame_bytes)
                        if len(raw) != frame_bytes:
                            break
                        img = np.frombuffer(raw, dtype=np.uint8).reshape((720, 1280, 3))
                        cv2.imshow("N3 Live Spectator View (Q zum Schliessen)", img)
                        if cv2.waitKey(1) & 0xFF == ord("q"):
                            break
                    cv2.destroyAllWindows()
                    ffmpeg_proc.terminate()
                    adb_proc.terminate()
            except Exception as e:
                self.log(f"[STREAM FEHLER] {e}")
            finally:
                self.spectator_running = False
                self.log("[STREAM -> PC] Spectator-Livestream beendet.")

        threading.Thread(target=_stream_worker, daemon=True).start()

    def stop_spectator_stream(self):
        self.spectator_running = False
        self._run_cmd(["taskkill", "/F", "/IM", "ffplay.exe"])

    def start_pc_to_goggles_stream(self, monitor_index=1, fps=60, sbs_3d=False):
        if self.pc_stream_running:
            return
        if not self.ensure_usb_and_adb(require_root=True):
            return

        self.pc_stream_running = True
        self.log(f"[PC -> BRILLE] Starte Bildschirm-Stream (Monitor #{monitor_index}, {fps} FPS, 3D-SBS={sbs_3d})...")

        def _pc_stream_worker():
            try:
                self.adb("forward", "tcp:5588", "tcp:5588")
                rx_bin = os.path.join(PAYLOAD_ARM64, "n3_display_rx")
                if os.path.exists(rx_bin):
                    self.adb("push", rx_bin, f"{REMOTE_TMP_DIR}/n3_display_rx")
                    self.adb("shell", f"chmod +x {REMOTE_TMP_DIR}/n3_display_rx && nohup {REMOTE_TMP_DIR}/n3_display_rx 5588 >/dev/null 2>&1 &")

                with mss.mss() as sct:
                    monitors = sct.monitors
                    mon = monitors[monitor_index] if monitor_index < len(monitors) else monitors[1]
                    w, h = 1920, 1080

                    if not os.path.exists(FFMPEG_EXE):
                        self.log("[FEHLER] FFmpeg nicht im Paket gefunden!")
                        self.pc_stream_running = False
                        return

                    ff_cmd = [
                        FFMPEG_EXE, "-y", "-f", "rawvideo", "-vcodec", "rawvideo",
                        "-pix_fmt", "bgr24", "-s", f"{w}x{h}", "-r", str(fps), "-i", "-",
                        "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                        "-b:v", "12M", "-f", "mpegts", "tcp://127.0.0.1:5588"
                    ]
                    ff_proc = self._popen_hidden(ff_cmd, stdin=subprocess.PIPE)

                    frame_time = 1.0 / fps
                    while self.pc_stream_running:
                        t0 = time.time()
                        shot = np.array(sct.grab(mon))[:, :, :3]
                        frame = cv2.resize(shot, (w, h), interpolation=cv2.INTER_LINEAR)

                        if sbs_3d:
                            half = cv2.resize(frame, (w // 2, h))
                            frame = np.hstack((half, half))

                        try:
                            ff_proc.stdin.write(frame.tobytes())
                        except Exception:
                            break

                        dt = time.time() - t0
                        if dt < frame_time:
                            time.sleep(frame_time - dt)

                    ff_proc.terminate()
            except Exception as e:
                self.log(f"[PC-STREAM FEHLER] {e}")
            finally:
                self.pc_stream_running = False
                self.adb("shell", "killall -9 n3_display_rx 2>/dev/null")
                self.log("[PC -> BRILLE] Bildschirm-Stream beendet.")

        threading.Thread(target=_pc_stream_worker, daemon=True).start()

    def stop_pc_to_goggles_stream(self):
        self.pc_stream_running = False

    def start_headtracking_bridge(self, udp_ip="127.0.0.1", udp_port=4242, sensitivity=1.0, invert_pitch=False, invert_yaw=False):
        if self.headtrack_running:
            return
        if not self.ensure_usb_and_adb(require_root=True):
            return

        self.headtrack_running = True
        self.log(f"[HEADTRACKING] Starte 100Hz IMU-Bridge -> OpenTrack UDP ({udp_ip}:{udp_port})...")

        def _ht_worker():
            try:
                imu_bin = os.path.join(PAYLOAD_ARM64, "n3_imu_bridge")
                if os.path.exists(imu_bin):
                    self.adb("shell", f"mkdir -p {REMOTE_TMP_DIR}")
                    self.adb("push", imu_bin, f"{REMOTE_TMP_DIR}/n3_imu_bridge")
                    self.adb("shell", f"chmod +x {REMOTE_TMP_DIR}/n3_imu_bridge && killall -9 n3_imu_bridge 2>/dev/null ; nohup {REMOTE_TMP_DIR}/n3_imu_bridge 5577 >/dev/null 2>&1 &")
                    time.sleep(1)
                    self.adb("forward", "tcp:5577", "tcp:5577")

                udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                tcp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                tcp_sock.settimeout(3.0)
                tcp_sock.connect(("127.0.0.1", 5577))

                buf = ""
                while self.headtrack_running:
                    data = tcp_sock.recv(256).decode("utf-8", errors="ignore")
                    if not data:
                        break
                    buf += data
                    while "\n" in buf:
                        line, buf = buf.split("\n", 1)
                        parts = line.strip().split(",")
                        if len(parts) == 3:
                            raw_y, raw_p, raw_r = float(parts[0]), float(parts[1]), float(parts[2])
                            self.imu_raw = [raw_y, raw_p, raw_r]

                            yaw = (raw_y - self.imu_offset[0]) * sensitivity * (-1.0 if invert_yaw else 1.0)
                            pitch = (raw_p - self.imu_offset[1]) * sensitivity * (-1.0 if invert_pitch else 1.0)
                            roll = (raw_r - self.imu_offset[2]) * sensitivity

                            packet = struct.pack("<6d", 0.0, 0.0, 0.0, yaw, pitch, roll)
                            udp_sock.sendto(packet, (udp_ip, int(udp_port)))
                            self.set_imu_display(f"Yaw: {yaw:+.1f}°  |  Pitch: {pitch:+.1f}°  |  Roll: {roll:+.1f}°")

                tcp_sock.close()
                udp_sock.close()
            except Exception as e:
                self.log(f"[HEADTRACKING FEHLER] {e}")
            finally:
                self.headtrack_running = False
                self.adb("shell", "killall -9 n3_imu_bridge 2>/dev/null")
                self.set_imu_display("Headtracking inaktiv")
                self.log("[HEADTRACKING] Bridge gestoppt.")

        threading.Thread(target=_ht_worker, daemon=True).start()

    def recenter_headtracking(self):
        self.imu_offset = list(self.imu_raw)
        self.log("[HEADTRACKING] Blickrichtung auf 0° / 0° zentriert!")

    def stop_headtracking_bridge(self):
        self.headtrack_running = False

    def start_watchdog(self):
        self.watchdog_active = True

        def _watch():
            while self.watchdog_active and self.analog_running:
                time.sleep(4)
                _, ui_pid, _ = self.adb("shell", "pidof dji_glasses")
                if not ui_pid:
                    self.log("[WATCHDOG] UI-Absturz erkannt! Stelle O4 wieder her...")
                    self.stop_and_restore_o4()
                    break
                _, bat_out, _ = self.adb("shell", "dumpsys battery | grep level")
                if "level:" in bat_out:
                    lvl = bat_out.split(":")[-1].strip()
                    self.set_battery(f"Brillen-Akku: {lvl}%")

        threading.Thread(target=_watch, daemon=True).start()

    def stop_and_restore_o4(self):
        self.watchdog_active = False
        self.analog_running = False
        self.pc_stream_running = False
        self.headtrack_running = False
        self.set_status("STELLE DJI O4 WIEDER HER...", "#f39c12")
        self.log("[STOP] Beende alle Mods & bereinige RAM...")

        restore_cmd = (
            f"touch {REMOTE_TMP_DIR}/DISABLED ; "
            f"killall -9 s2_sdr_daemon n3_display_rx n3_imu_bridge 2>/dev/null ; "
            f"setprop wrap.dji_glasses '' ; "
            f"rm -rf {REMOTE_TMP_DIR} ; "
            f"killall dji_glasses"
        )
        self.adb("shell", restore_cmd)
        time.sleep(2)
        self.set_status("DJI O4 WIEDERHERGESTELLT (WERKSZUSTAND)", "#3498db")
        self.set_battery("Brillen-Akku: --%")
        self.log("[STOP] DJI O4 Digital-System ist wieder im Originalzustand.")

class N3AnalogStudioApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.title("N3 Analog Studio v2.0 — Analog, Spectator-Stream, 2. Monitor & Headtracking")
        self.geometry("880x730")
        self.resizable(False, False)

        self.saved_preset = self._load_preset_from_disk()
        self.backend = N3StudioBackend(
            self.append_log,
            self.update_status_badge,
            self.update_battery_label,
            self.update_imu_label
        )
        self._build_ui()

    def _load_preset_from_disk(self) -> dict:
        default = {
            "band": "Raceband (R)",
            "channel": "5",
            "theme": "Standard HUD (Akku + Signal + Kanal)",
            "aspect": "16:9 Full Stretch (Vollbild)",
            "profile": "Tinywhoop Low-Latency (NTSC 60Hz)",
            "brightness": 50,
            "contrast": 50,
            "saturation": 50,
        }
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    default.update(json.load(f))
            except Exception:
                pass
        return default

    def _save_preset_to_disk(self):
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(self.get_current_preset(), f, indent=2)
        except Exception:
            pass

    def get_current_preset(self) -> dict:
        return {
            "band": self.var_band.get(),
            "channel": self.var_channel.get(),
            "theme": self.var_theme.get(),
            "aspect": self.var_aspect.get(),
            "profile": self.var_profile.get(),
            "brightness": self.slider_bright.get(),
            "contrast": self.slider_contrast.get(),
            "saturation": self.slider_sat.get(),
        }

    def _build_ui(self):
        header = ctk.CTkFrame(self, corner_radius=10)
        header.pack(fill="x", padx=20, pady=(15, 8))

        ctk.CTkLabel(header, text="N3 ANALOG STUDIO v2.0", font=ctk.CTkFont(size=20, weight="bold")).pack(side="left", padx=15, pady=10)

        self.battery_lbl = ctk.CTkLabel(header, text="Brillen-Akku: --%", font=ctk.CTkFont(size=12, weight="bold"), text_color="#95a5a6")
        self.battery_lbl.pack(side="left", padx=12)

        self.btn_global_stop = ctk.CTkButton(
            header,
            text="■ NOT-AUS / O4 RESTORE",
            width=180,
            height=30,
            fg_color="#c0392b",
            hover_color="#962d22",
            font=ctk.CTkFont(size=12, weight="bold"),
            command=lambda: threading.Thread(target=self.backend.stop_and_restore_o4, daemon=True).start()
        )
        self.btn_global_stop.pack(side="right", padx=10, pady=10)

        self.status_badge = ctk.CTkLabel(
            header,
            text="BEREIT (N3 VERBINDEN)",
            fg_color="#34495e",
            corner_radius=6,
            padx=10,
            pady=5,
            font=ctk.CTkFont(size=11, weight="bold")
        )
        self.status_badge.pack(side="right", padx=5, pady=10)

        self.tabs = ctk.CTkTabview(self, height=390)
        self.tabs.pack(fill="x", padx=20, pady=5)

        self.tab_analog = self.tabs.add("  1. Analog FPV & Bild-Tuning  ")
        self.tab_spectator = self.tabs.add("  2. Live-Stream auf PC (Spectator)  ")
        self.tab_pc_vr = self.tabs.add("  3. 2. Bildschirm, Simulator & Headtracking  ")

        self._build_tab_analog()
        self._build_tab_spectator()
        self._build_tab_pc_vr()

        self.log_box = ctk.CTkTextbox(
            self,
            height=200,
            font=ctk.CTkFont(family="Consolas", size=12),
            fg_color="#141414",
            text_color="#ecf0f1"
        )
        self.log_box.pack(fill="both", expand=True, padx=20, pady=(5, 15))
        self.append_log("N3 Analog Studio v2.0 bereit. Schalte die Goggles N3 ein und verbinde sie per USB-C.")

    def _build_tab_analog(self):
        fav_row = ctk.CTkFrame(self.tab_analog, fg_color="transparent")
        fav_row.pack(fill="x", padx=10, pady=(5, 8))
        ctk.CTkLabel(fav_row, text="1-Klick Presets:", font=ctk.CTkFont(size=12, weight="bold")).pack(side="left", padx=(0, 8))

        ctk.CTkButton(fav_row, text="Whoop R5 Clean (4:3)", height=26, fg_color="#2c3e50",
                      command=lambda: self.apply_quick_preset("Raceband (R)", "5", "Clean View (Brillen-OSD komplett aus)", "4:3 Original (Runde Kreise / Balken)", "Tinywhoop Low-Latency (NTSC 60Hz)")).pack(side="left", padx=4)
        ctk.CTkButton(fav_row, text="Race R1 Minimal (16:9)", height=26, fg_color="#2c3e50",
                      command=lambda: self.apply_quick_preset("Raceband (R)", "1", "Race Minimal (Nur Kanal + dB)", "16:9 Full Stretch (Vollbild)", "Tinywhoop Low-Latency (NTSC 60Hz)")).pack(side="left", padx=4)
        ctk.CTkButton(fav_row, text="Freestyle F4 Standard", height=26, fg_color="#2c3e50",
                      command=lambda: self.apply_quick_preset("FatShark (F)", "4", "Standard HUD (Akku + Signal + Kanal)", "14:9 Hybrid-Stretch", "Freestyle Diversity (Auto NTSC/PAL)")).pack(side="left", padx=4)

        self.var_band = ctk.StringVar(value=self.saved_preset["band"])
        self.var_channel = ctk.StringVar(value=self.saved_preset["channel"])
        self.var_theme = ctk.StringVar(value=self.saved_preset["theme"])
        self.var_aspect = ctk.StringVar(value=self.saved_preset["aspect"])
        self.var_profile = ctk.StringVar(value=self.saved_preset["profile"])

        r1 = ctk.CTkFrame(self.tab_analog, fg_color="transparent")
        r1.pack(fill="x", padx=10, pady=4)
        ctk.CTkLabel(r1, text="Band:", width=50, anchor="w").pack(side="left")
        ctk.CTkOptionMenu(r1, values=list(FREQ_TABLE.keys()), variable=self.var_band, width=145, command=self._on_preset_changed).pack(side="left", padx=(0, 10))
        ctk.CTkLabel(r1, text="Kanal:", width=45, anchor="w").pack(side="left")
        ctk.CTkOptionMenu(r1, values=[str(i) for i in range(1, 9)], variable=self.var_channel, width=70, command=self._on_preset_changed).pack(side="left", padx=(0, 10))

        self.freq_lbl = ctk.CTkLabel(r1, text="", font=ctk.CTkFont(size=13, weight="bold"), text_color="#1abc9c", width=130)
        self.freq_lbl.pack(side="left", padx=5)

        ctk.CTkButton(r1, text="⚡ Live-Update senden", width=165, height=28, fg_color="#2980b9",
                      command=lambda: threading.Thread(target=self.backend.live_update_tuning_and_channel, args=(self.get_current_preset(),), daemon=True).start()).pack(side="right")

        r2 = ctk.CTkFrame(self.tab_analog, fg_color="transparent")
        r2.pack(fill="x", padx=10, pady=4)
        ctk.CTkLabel(r2, text="OSD:", width=50, anchor="w").pack(side="left")
        ctk.CTkOptionMenu(r2, values=list(THEME_MODES.keys()), variable=self.var_theme, width=250, command=self._on_preset_changed).pack(side="left", padx=(0, 15))
        ctk.CTkLabel(r2, text="Format:", width=55, anchor="w").pack(side="left")
        ctk.CTkOptionMenu(r2, values=list(ASPECT_MODES.keys()), variable=self.var_aspect, width=240, command=self._on_preset_changed).pack(side="left")

        sliders_frame = ctk.CTkFrame(self.tab_analog, corner_radius=8)
        sliders_frame.pack(fill="x", padx=10, pady=8)

        self.slider_bright = self._add_slider_row(sliders_frame, "Helligkeit:", self.saved_preset["brightness"])
        self.slider_contrast = self._add_slider_row(sliders_frame, "Kontrast:", self.saved_preset["contrast"])
        self.slider_sat = self._add_slider_row(sliders_frame, "Sättigung:", self.saved_preset["saturation"])

        self._update_freq_display()

        act_row = ctk.CTkFrame(self.tab_analog, fg_color="transparent")
        act_row.pack(fill="x", padx=10, pady=(6, 4))

        self.btn_start_analog = ctk.CTkButton(
            act_row,
            text="▶  ANALOG-MOD STARTEN (RAM-ONLY)",
            height=44,
            font=ctk.CTkFont(size=14, weight="bold"),
            fg_color="#27ae60",
            hover_color="#219150",
            command=self.on_start_analog_clicked
        )
        self.btn_start_analog.pack(side="left", expand=True, fill="x", padx=(0, 8))

        ctk.CTkButton(
            act_row,
            text="⬇ DVR-VIDEOS AUF PC LADEN",
            height=44,
            width=210,
            font=ctk.CTkFont(size=13, weight="bold"),
            fg_color="#8e44ad",
            hover_color="#732d91",
            command=lambda: threading.Thread(target=self.backend.download_dvr_files, daemon=True).start()
        ).pack(side="right")

    def _add_slider_row(self, parent, label_text, init_val):
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", padx=12, pady=3)
        ctk.CTkLabel(row, text=label_text, width=85, anchor="w").pack(side="left")
        val_lbl = ctk.CTkLabel(row, text=f"{int(init_val)}%", width=45)
        val_lbl.pack(side="right")
        slider = ctk.CTkSlider(row, from_=0, to=100, number_of_steps=100,
                               command=lambda v: (val_lbl.configure(text=f"{int(v)}%"), self._save_preset_to_disk()))
        slider.set(init_val)
        slider.pack(side="left", expand=True, fill="x", padx=10)
        return slider

    def _build_tab_spectator(self):
        info = ctk.CTkLabel(
            self.tab_spectator,
            text="Streamt das Live-Bild deiner Goggles N3 (Analog-FPV oder DJI O4) per USB-C mit 30–60 FPS auf deinen PC.\nIdeal für Zuschauer am Spot oder zum Abgreifen in OBS / Discord.",
            justify="left",
            text_color="#bdc3c7"
        )
        info.pack(anchor="w", padx=15, pady=(12, 15))

        opt_row = ctk.CTkFrame(self.tab_spectator, fg_color="transparent")
        opt_row.pack(fill="x", padx=15, pady=8)

        ctk.CTkLabel(opt_row, text="Bildrate (FPS):", width=110, anchor="w").pack(side="left")
        self.var_spec_fps = ctk.StringVar(value="60 FPS")
        ctk.CTkOptionMenu(opt_row, values=["30 FPS", "60 FPS"], variable=self.var_spec_fps, width=120).pack(side="left", padx=(0, 25))

        ctk.CTkLabel(opt_row, text="Bitrate:", width=65, anchor="w").pack(side="left")
        self.var_spec_bitrate = ctk.StringVar(value="8 Mbps (Standard)")
        ctk.CTkOptionMenu(opt_row, values=["4 Mbps (Low Latency)", "8 Mbps (Standard)", "15 Mbps (High Quality)"], variable=self.var_spec_bitrate, width=185).pack(side="left")

        btn_row = ctk.CTkFrame(self.tab_spectator, fg_color="transparent")
        btn_row.pack(fill="x", padx=15, pady=25)

        ctk.CTkButton(
            btn_row,
            text="📺  LIVE-BILD AUF PC STARTEN",
            height=50,
            font=ctk.CTkFont(size=14, weight="bold"),
            fg_color="#2980b9",
            hover_color="#1f618d",
            command=self.on_start_spectator_clicked
        ).pack(side="left", expand=True, fill="x", padx=(0, 10))

        ctk.CTkButton(
            btn_row,
            text="■  LIVESTREAM BEENDEN",
            height=50,
            width=200,
            font=ctk.CTkFont(size=14, weight="bold"),
            fg_color="#7f8c8d",
            hover_color="#636e72",
            command=self.backend.stop_spectator_stream
        ).pack(side="right")

    def _build_tab_pc_vr(self):
        scr_frame = ctk.CTkFrame(self.tab_pc_vr, corner_radius=8)
        scr_frame.pack(fill="x", padx=12, pady=(8, 8))

        ctk.CTkLabel(scr_frame, text="PC-Bildschirm / 2. Monitor in Goggles N3 streamen (Simulator & Kino)", font=ctk.CTkFont(size=13, weight="bold")).pack(anchor="w", padx=12, pady=(8, 4))

        r_scr = ctk.CTkFrame(scr_frame, fg_color="transparent")
        r_scr.pack(fill="x", padx=12, pady=(4, 10))

        ctk.CTkLabel(r_scr, text="Monitor:", width=65, anchor="w").pack(side="left")
        self.var_monitor = ctk.StringVar(value="Monitor 1 (Hauptbildschirm)")
        ctk.CTkOptionMenu(r_scr, values=["Monitor 1 (Hauptbildschirm)", "Monitor 2 (Zweiter Bildschirm)"], variable=self.var_monitor, width=215).pack(side="left", padx=(0, 12))

        self.var_sbs_3d = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(r_scr, text="3D-SBS Kino-Modus", variable=self.var_sbs_3d).pack(side="left", padx=10)

        ctk.CTkButton(r_scr, text="▶ Stream starten", width=135, height=32, fg_color="#27ae60",
                      command=self.on_start_pc_stream_clicked).pack(side="right", padx=(5, 0))
        ctk.CTkButton(r_scr, text="■ Stop", width=70, height=32, fg_color="#c0392b",
                      command=self.backend.stop_pc_to_goggles_stream).pack(side="right", padx=5)

        ht_frame = ctk.CTkFrame(self.tab_pc_vr, corner_radius=8)
        ht_frame.pack(fill="x", padx=12, pady=6)

        ht_top = ctk.CTkFrame(ht_frame, fg_color="transparent")
        ht_top.pack(fill="x", padx=12, pady=(8, 4))
        ctk.CTkLabel(ht_top, text="Echtzeit-Headtracking Bridge (OpenTrack UDP Port 4242)", font=ctk.CTkFont(size=13, weight="bold")).pack(side="left")
        self.imu_lbl = ctk.CTkLabel(ht_top, text="Headtracking inaktiv", text_color="#1abc9c", font=ctk.CTkFont(size=12, weight="bold"))
        self.imu_lbl.pack(side="right")

        r_ht1 = ctk.CTkFrame(ht_frame, fg_color="transparent")
        r_ht1.pack(fill="x", padx=12, pady=4)
        ctk.CTkLabel(r_ht1, text="Empfindlichkeit:", width=105, anchor="w").pack(side="left")
        self.slider_ht_sens = ctk.CTkSlider(r_ht1, from_=0.2, to=3.0, width=160)
        self.slider_ht_sens.set(1.0)
        self.slider_ht_sens.pack(side="left", padx=(0, 15))

        self.var_inv_pitch = ctk.BooleanVar(value=False)
        self.var_inv_yaw = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(r_ht1, text="Pitch invertieren", variable=self.var_inv_pitch).pack(side="left", padx=8)
        ctk.CTkCheckBox(r_ht1, text="Yaw invertieren", variable=self.var_inv_yaw).pack(side="left", padx=8)

        r_ht2 = ctk.CTkFrame(ht_frame, fg_color="transparent")
        r_ht2.pack(fill="x", padx=12, pady=(4, 10))
        ctk.CTkButton(r_ht2, text="▶ Headtracking starten", height=34, fg_color="#2980b9",
                      command=self.on_start_ht_clicked).pack(side="left", expand=True, fill="x", padx=(0, 6))
        ctk.CTkButton(r_ht2, text="◎ Blick zentrieren (0°)", height=34, fg_color="#8e44ad",
                      command=self.backend.recenter_headtracking).pack(side="left", expand=True, fill="x", padx=6)
        ctk.CTkButton(r_ht2, text="■ Stop", height=34, width=90, fg_color="#7f8c8d",
                      command=self.backend.stop_headtracking_bridge).pack(side="right", padx=(6, 0))

    def _on_preset_changed(self, _=None):
        self._update_freq_display()
        self._save_preset_to_disk()

    def _update_freq_display(self):
        band = self.var_band.get()
        ch = int(self.var_channel.get())
        mhz = FREQ_TABLE[band][ch - 1]
        code = BAND_CODES[band]
        self.freq_lbl.configure(text=f"{code}{ch} • {mhz} MHz")

    def apply_quick_preset(self, band, channel, theme, aspect, profile):
        self.var_band.set(band)
        self.var_channel.set(channel)
        self.var_theme.set(theme)
        self.var_aspect.set(aspect)
        self.var_profile.set(profile)
        self._on_preset_changed()
        self.append_log(f"[PRESET] Favorit geladen: {BAND_CODES[band]}{channel} | {aspect}")

    def append_log(self, msg: str):
        ts = time.strftime("%H:%M:%S")
        self.after(0, lambda: (self.log_box.insert("end", f"[{ts}] {msg}\n"), self.log_box.see("end")))

    def update_status_badge(self, text: str, color: str):
        self.after(0, lambda: self.status_badge.configure(text=text, fg_color=color))

    def update_battery_label(self, text: str):
        self.after(0, lambda: self.battery_lbl.configure(text=text))

    def update_imu_label(self, text: str):
        self.after(0, lambda: self.imu_lbl.configure(text=text))

    def on_start_analog_clicked(self):
        self._save_preset_to_disk()
        self.btn_start_analog.configure(state="disabled")
        preset = self.get_current_preset()

        def _run():
            try:
                self.update_status_badge("STARTE ANALOG-MOD...", "#e67e22")
                if self.backend.start_analog_ram_only(preset):
                    code = BAND_CODES[preset["band"]]
                    ch = int(preset["channel"])
                    mhz = FREQ_TABLE[preset["band"]][ch - 1]
                    self.update_status_badge(f"ANALOG AKTIV ({code}{ch} • {mhz} MHz)", "#2ecc71")
                else:
                    self.update_status_badge("FEHLER / ABGEBROCHEN", "#c0392b")
            finally:
                self.after(0, lambda: self.btn_start_analog.configure(state="normal"))

        threading.Thread(target=_run, daemon=True).start()

    def on_start_spectator_clicked(self):
        fps = 60 if "60" in self.var_spec_fps.get() else 30
        mbps = int(self.var_spec_bitrate.get().split()[0])
        threading.Thread(target=self.backend.start_spectator_stream, args=(fps, mbps), daemon=True).start()

    def on_start_pc_stream_clicked(self):
        mon_idx = 2 if "Monitor 2" in self.var_monitor.get() else 1
        sbs = self.var_sbs_3d.get()
        threading.Thread(target=self.backend.start_pc_to_goggles_stream, args=(mon_idx, 60, sbs), daemon=True).start()

    def on_start_ht_clicked(self):
        sens = float(self.slider_ht_sens.get())
        inv_p = self.var_inv_pitch.get()
        inv_y = self.var_inv_yaw.get()
        threading.Thread(target=self.backend.start_headtracking_bridge, args=("127.0.0.1", 4242, sens, inv_p, inv_y), daemon=True).start()

if __name__ == "__main__":
    app = N3AnalogStudioApp()
    app.mainloop()
