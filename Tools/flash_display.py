#!/usr/bin/env python3
"""Build and flash the Laserfabriken display (ESP32-S3, Guition JC3636K718C).

Asks which firmware to build, builds it with arduino-cli (the copy bundled
with Arduino IDE is found automatically), waits for the display to show up
in its ROM bootloader, flashes, verifies, and tells you when to move the
cable back.

    flash_display.py                  # menu: which variant, then build + flash
    flash_display.py --variant usbc   # no menu (usbc | uart | demo)
    flash_display.py --build-only     # compile, don't flash
    flash_display.py --flash-only     # flash the last build of the chosen variant
    flash_display.py --knob-debug     # add encoder diagnostics ('# knob ...' lines)
    flash_display.py --variant uart --bridge   # flash through the UGN board (no BOOT, no cable move)

Variants:
    usbc   for the SPUD board: the display is a USB host on SPUD's USB-C
           (branch usb-c-Test = this working tree). Board settings: USB Mode
           "USB-OTG (TinyUSB)", USB CDC On Boot "Disabled".
    uart   for the UGN board: UART0 over the FPC to UGN's M8 connector
           (branch main, exported with git archive -- nothing in the working
           tree is touched). Board settings: USB Mode "Hardware CDC and JTAG",
           USB CDC On Boot "Enabled". UGN only; SPUD has no FPC.
    demo   (not in the menu, --variant demo) usbc source with a simulated
           STM32 inside the display (-DSTM_LINK_FAKE); no board needed.

Why BOOT must be held: in USB-host mode the display never shows up on a PC,
so the ROM bootloader has to be entered by hand -- hold BOOT while the display
gets power, then release. The script waits for that.

Two ways to flash:
    USB    the display's own USB-C, ROM bootloader entered with BOOT (above).
    bridge (uart only, --bridge) through the UGN board's USB port: the STM32
           power-cycles the display with GPIO0 low, then relays bytes between
           its USB-CDC port and the display UART (115200) while esptool runs.
           The display stays mounted on the FPC. Slower (~1 min for the app).
           Protocol: Laserfabriken/Docs/esp32_display_firmware_update.md.
           Needs pyserial (pip install pyserial); esptool is taken from the
           ESP32 core.

Requirements: python3, arduino-cli (or Arduino IDE), ESP32 core 3.3.12+ with
the libraries listed in README 2.1. No pip packages, except pyserial for
--bridge.
"""
import argparse, glob, os, re, shutil, subprocess, sys, time

HERE   = os.path.dirname(os.path.abspath(__file__))
ROOT   = os.path.abspath(os.path.join(HERE, ".."))
SKETCH = os.path.join(ROOT, "KnobRGBControl")
BUILD  = os.path.join(HERE, "build")          # Tools/build/<variant>/ (gitignored)

FQBN_COMMON = ("UploadSpeed=921600,MSCOnBoot=default,DFUOnBoot=default,UploadMode=default,"
               "CPUFreq=240,FlashMode=qio120,FlashSize=16M,PartitionScheme=huge_app,"
               "DebugLevel=none,PSRAM=opi,LoopCore=1,EventsCore=1,EraseFlash=none,"
               "JTAGAdapter=default,ZigbeeMode=default")
# USB-host firmware: USB Mode "USB-OTG (TinyUSB)", USB CDC On Boot "Disabled"
FQBN_OTG   = "esp32:esp32:esp32s3:USBMode=default,CDCOnBoot=default," + FQBN_COMMON
# UART firmware:     USB Mode "Hardware CDC and JTAG", USB CDC On Boot "Enabled"
FQBN_HWCDC = "esp32:esp32:esp32s3:USBMode=hwcdc,CDCOnBoot=cdc," + FQBN_COMMON

VARIANTS = {
    "usbc": {"title": "USB-C mot SPUD-kortet  (gren usb-c-Test, arbetskatalogen)",
             "fqbn": FQBN_OTG,   "flags": [],                  "ref": None,   "menu": True},
    "uart": {"title": "UART mot UGN-kortet    (gren main)",
             "fqbn": FQBN_HWCDC, "flags": [],                  "ref": "main", "menu": True},
    "demo": {"title": "Demo:  simulerad STM32 i displayen, inget kort",
             "fqbn": FQBN_OTG,   "flags": ["-DSTM_LINK_FAKE"], "ref": None,   "menu": False},
}

# The arduino-cli bundled with Arduino IDE 2 comes first: a separately installed
# arduino-cli (apt, brew, winget ...) can have its own data directory, and then
# it does not see the cores and libraries installed through the IDE.
_LOCAL = os.environ.get("LOCALAPPDATA", "")
_IDE_CLI = "resources/app/lib/backend/resources/arduino-cli"
ARDUINO_CLI_CANDIDATES = [
    "/opt/arduino-ide/" + _IDE_CLI,                                         # Linux (Arch, .deb)
    "/usr/lib/arduino-ide/" + _IDE_CLI,
    os.path.expanduser("~/arduino-ide/" + _IDE_CLI),                        # Linux, unpacked zip/AppImage
    "/Applications/Arduino IDE.app/Contents/Resources/app/lib/backend/resources/arduino-cli",  # macOS
    os.path.join(_LOCAL, "Programs", "Arduino IDE", *_IDE_CLI.split("/")) + ".exe",            # Windows, per user
    os.path.join("C:\\Program Files", "Arduino IDE", *_IDE_CLI.split("/")) + ".exe",            # Windows, all users
    "arduino-cli",                                                          # PATH
    os.path.expanduser("~/.local/bin/arduino-cli"),
]
# Arduino IDE 2 runs its arduino-cli with this config file (data and sketchbook
# directories, board manager URLs). Without it the CLI falls back to defaults,
# which is the usual reason it says a core is missing that the IDE has.
IDE_CONFIG = os.path.expanduser(os.path.join("~", ".arduinoIDE", "arduino-cli.yaml"))

def find_arduino_cli(explicit, config):
    """Return the arduino-cli command as an argv prefix (path + --config-file)."""
    for c in ([explicit] if explicit else []) + ARDUINO_CLI_CANDIDATES:
        path = shutil.which(c) or (c if os.path.isfile(c) and os.access(c, os.X_OK) else None)
        if path:
            cfg = config if config is not None else (IDE_CONFIG if os.path.isfile(IDE_CONFIG) else "")
            return [path] + (["--config-file", cfg] if cfg else [])
    sys.exit("arduino-cli hittades inte. Installera Arduino IDE eller arduino-cli, eller ange --arduino-cli <sökväg>.")

def check_core(cli):
    p = subprocess.run(cli + ["core", "list"], capture_output=True, text=True)
    out = p.stdout
    for line in out.splitlines():
        if line.startswith("esp32:esp32"):
            ver = line.split()[1]
            major, minor, patch = (int(x) for x in ver.split(".")[:3])
            if (major, minor, patch) < (3, 3, 12):
                sys.exit(f"ESP32-kärna {ver} är för gammal: host-länken kräver 3.3.12 eller nyare (USBHost-biblioteket).")
            return ver
    cores = [l for l in out.splitlines() if re.match(r"\w[\w-]*:\w", l)]   # rows, not progress output
    cfg = subprocess.run(cli + ["config", "get", "directories.data"], capture_output=True, text=True).stdout.strip()
    msg = [f"ESP32-kärnan (esp32:esp32) syns inte för {' '.join(cli)}",
           f"  den letar i: {cfg or '(okänt)'}",
           "  installerade kärnor enligt den:", *("    " + l for l in cores or ["(inga)"])]
    if "arduino:esp32" in out:
        msg.append("  'arduino:esp32' är Arduinos kärna för Nano ESP32, inte rätt. Installera 'esp32 by Espressif Systems' i Boards Manager.")
    msg += ["  Är kärnan installerad i Arduino IDE men syns inte här, använder scriptet en annan arduino-cli eller",
            "  datakatalog än IDE:n. Ange IDE:ns med --arduino-cli <sökväg> och/eller --config <arduino-cli.yaml>."]
    sys.exit("\n".join(msg))

def choose_variant():
    print("Vilken firmware ska byggas?")
    keys = [k for k, v in VARIANTS.items() if v["menu"]]
    for i, k in enumerate(keys, 1):
        print(f"  {i}) {k:<5} {VARIANTS[k]['title']}")
    while True:
        ans = input(f"Val [1-{len(keys)}]: ").strip().lower()
        if ans in keys:
            return ans
        if ans.isdigit() and 1 <= int(ans) <= len(keys):
            return keys[int(ans) - 1]
        print("  ange en siffra eller namnet")

def choose_method():
    print("\nHur ska displayen flashas?")
    print("  1) usb    displayens egen USB-C (BOOT-knappen)")
    print("  2) bridge genom UGN-kortets USB-port (displayen sitter kvar på FPC:n)")
    while True:
        ans = input("Val [1-2]: ").strip().lower()
        if ans in ("1", "usb"):
            return False
        if ans in ("2", "bridge"):
            return True
        print("  ange 1 eller 2")

def export_sketch(ref, dest):
    """Export KnobRGBControl/ from a git ref into dest/KnobRGBControl (read-only copy)."""
    if os.path.isdir(dest):
        shutil.rmtree(dest)
    os.makedirs(dest)
    tar = subprocess.run(["git", "-C", ROOT, "archive", "--format=tar", ref, "KnobRGBControl"],
                         capture_output=True)
    if tar.returncode != 0:
        sys.exit(f"git archive {ref} misslyckades: {tar.stderr.decode(errors='replace').strip()}")
    subprocess.run(["tar", "-x", "-C", dest], input=tar.stdout, check=True)
    sha = subprocess.run(["git", "-C", ROOT, "rev-parse", "--short", ref], capture_output=True, text=True).stdout.strip()
    print(f"  källkod: gren/ref '{ref}' ({sha}) exporterad till {os.path.relpath(dest, ROOT)}/")
    return os.path.join(dest, "KnobRGBControl")

def build(cli, variant, knob_debug, ref_override=None):
    v = VARIANTS[variant]
    out_dir = os.path.join(BUILD, variant)
    os.makedirs(out_dir, exist_ok=True)
    ref = ref_override or v["ref"]
    sketch = export_sketch(ref, os.path.join(out_dir, "src")) if ref else SKETCH
    if not ref:
        print(f"  källkod: arbetskatalogen {os.path.relpath(SKETCH, ROOT)}/")
    flags = list(v["flags"]) + (["-DKNOB_DEBUG"] if knob_debug else [])
    if knob_debug and ref:
        print("  obs: --knob-debug har ingen effekt i UART-varianten (finns bara i usb-c-Test)")
    cmd = cli + ["compile", "--fqbn", v["fqbn"], "--build-path", out_dir, "--warnings", "none"]
    if flags:
        cmd += ["--build-property", "compiler.cpp.extra_flags=" + " ".join(flags)]
    cmd.append(sketch)
    mode = "USB-OTG (TinyUSB), CDC On Boot Disabled" if v["fqbn"] is FQBN_OTG else "Hardware CDC and JTAG, CDC On Boot Enabled"
    print(f"\nBygger '{variant}'{' + KNOB_DEBUG' if knob_debug else ''} ...  USB-läge: {mode}; flaggor: {' '.join(flags) or 'inga'}")
    t0 = time.time()
    p = subprocess.run(cmd, capture_output=True, text=True)
    log = p.stdout + p.stderr
    with open(os.path.join(out_dir, "compile.log"), "w") as f:
        f.write(log)
    if p.returncode != 0:
        errs = [l for l in log.splitlines() if "error" in l.lower()]
        print("\n".join(errs[-15:]) or log[-3000:], file=sys.stderr)
        sys.exit(f"kompileringen misslyckades (hela loggen: {out_dir}/compile.log)")
    for l in log.splitlines():
        if l.startswith("Sketch uses") or l.startswith("Global variables"):
            print("  " + l)
    print(f"  klart på {time.time() - t0:.0f} s -> {os.path.relpath(out_dir, ROOT)}/")
    return out_dir

def find_display_port():
    """Linux: by-id name. macOS: usbmodem tty. Windows: give --port COMx."""
    for p in glob.glob("/dev/serial/by-id/*Espressif*") + sorted(glob.glob("/dev/cu.usbmodem*")):
        return os.path.realpath(p)
    return None

def wait_for_bootloader(timeout_s):
    port = find_display_port()
    if port:
        print(f"\nDisplayen syns redan på {port} (bootloader eller UART-firmware med USB-CDC).")
        return port
    print("\nDisplayen syns inte på datorn. Så här sätter du den i bootloadern:")
    print("  1. Dra ur displayens USB-C-kabel.")
    print("  2. Håll BOOT nedtryckt.")
    print("  3. Sätt i kabeln i datorn, vänta en sekund, släpp BOOT.")
    print(f"Väntar upp till {timeout_s} s ...", end="", flush=True)
    t0 = time.time()
    while time.time() - t0 < timeout_s:
        port = find_display_port()
        if port:
            print(f"\n  hittad: {port}")
            time.sleep(1.0)       # let the tty settle
            return port
        time.sleep(0.5)
        print(".", end="", flush=True)
    print()
    sys.exit("displayen dök aldrig upp. Var BOOT nedtryckt i det ögonblick kabeln sattes i?")

def flash(cli, variant, out_dir, port):
    cmd = cli + ["upload", "--fqbn", VARIANTS[variant]["fqbn"], "--input-dir", out_dir, "-p", port, SKETCH]
    print(f"Flashar från {os.path.relpath(out_dir, ROOT)}/ via {port} ...")
    p = subprocess.run(cmd, capture_output=True, text=True)
    log = p.stdout + p.stderr
    with open(os.path.join(out_dir, "upload.log"), "w") as f:
        f.write(log)
    verified = log.count("Hash of data verified")
    if p.returncode != 0 or verified == 0:
        tail = [l for l in log.splitlines() if l.strip()][-12:]
        print("\n".join(tail), file=sys.stderr)
        sys.exit(f"flashningen misslyckades (loggen: {out_dir}/upload.log)")
    print(f"  skrivet och verifierat ({verified} segment), displayen startar om")

# ── Flashing through the UGN board (STM32 USB-CDC <-> display UART bridge) ──
BRIDGE_BAUD = 115200          # the display UART's fixed rate; the STM32 never changes it

def find_stm_port():
    """The UGN board's USB-CDC port (USB product "Laserfabriken Laser Controller")."""
    for p in sorted(glob.glob("/dev/serial/by-id/*Laserfabriken*")):
        return os.path.realpath(p)
    try:
        from serial.tools import list_ports
        for p in list_ports.comports():
            if "Laserfabriken" in f"{p.manufacturer} {p.product} {p.description}":
                return p.device
    except ImportError:
        pass
    return None

def find_esptool(cli):
    """esptool from the ESP32 core (newest version), else 'python -m esptool'.
    Returns (argv prefix, major version)."""
    data = subprocess.run(cli + ["config", "get", "directories.data"], capture_output=True, text=True).stdout.strip()
    cands = []
    for d in glob.glob(os.path.join(data, "packages", "esp32", "tools", "esptool_py", "*")):
        exe = os.path.join(d, "esptool.exe" if os.name == "nt" else "esptool")
        m = re.match(r"(\d+)\.(\d+)\.(\d+)", os.path.basename(d))
        if m and os.path.isfile(exe) and os.access(exe, os.X_OK):
            cands.append((tuple(int(x) for x in m.groups()), exe))
    if cands:
        ver, exe = max(cands)
        return [exe], ver[0]
    try:
        import esptool
        return [sys.executable, "-m", "esptool"], int(esptool.__version__.split(".")[0])
    except ImportError:
        sys.exit("esptool hittades varken i ESP32-kärnan eller som Python-modul (pip install esptool)")

def flash_args(out_dir):
    """Offsets and files arduino-cli wrote for this build (flash_args). Its
    --flash-* options are dropped: like Arduino's own upload (and the old
    Laserfabriken/Tools/display-updater) the image headers are written as
    built ('keep'), not rewritten to flash_args' dio/80m."""
    path = os.path.join(out_dir, "flash_args")
    if not os.path.isfile(path):
        sys.exit(f"{path} saknas; bygg om varianten")
    opts, files = [], []
    with open(path) as f:
        for line in f:
            parts = line.split()
            if not parts:
                continue
            if parts[0].startswith("--"):
                opts += parts
            else:
                files += [parts[0], os.path.join(out_dir, parts[1])]
    return opts, files

def _read_until(ser, marker, timeout_s):
    deadline = time.monotonic() + timeout_s
    buf = b""
    while time.monotonic() < deadline:
        chunk = ser.read(ser.in_waiting or 1)
        if chunk:
            buf += chunk
            if marker.encode() in buf:
                return buf.decode(errors="replace")
    return None

def _command(ser, cmd, marker, timeout_s=5.0):
    ser.reset_input_buffer()
    ser.write((cmd + "\r\n").encode())
    return _read_until(ser, marker, timeout_s)

def flash_bridge(cli, out_dir, stm_port):
    try:
        import serial
    except ImportError:
        sys.exit("--bridge behöver pyserial: pip install pyserial")
    esptool, esptool_major = find_esptool(cli)
    _, files = flash_args(out_dir)
    v5 = esptool_major >= 5
    keep = ["--flash-mode", "keep", "--flash-freq", "keep", "--flash-size", "keep"]
    opts = keep if v5 else [o.replace("-", "_") if o.startswith("--") else o for o in keep]
    cmd = esptool + ["--chip", "esp32s3", "--port", stm_port, "--baud", str(BRIDGE_BAUD),
                     "--before", "no-reset" if v5 else "no_reset",
                     "--after", "no-reset" if v5 else "no_reset",
                     "write-flash" if v5 else "write_flash", "-z"] + opts + files

    ser = serial.Serial(stm_port, BRIDGE_BAUD, timeout=0.2)
    time.sleep(0.5)                     # the board prints its banner when the port opens
    # Until pyserial has put the tty in raw mode, Linux echoes whatever the
    # board sends (banner, 'disp>' monitor lines) straight back into the
    # board's command line. End that half-line before the first command.
    ser.write(b"\r\n")
    time.sleep(0.3)
    ser.reset_input_buffer()
    rc = None
    dispmon_was_on = False
    try:
        # The display monitor would otherwise mirror the ESP32's boot output
        # onto this port until the relay starts. Older firmware: no reply, fine.
        r = _command(ser, "dispmon", "Display monitor:", 1.0)
        if r is not None:
            r += _read_until(ser, "\n", 0.5) or ""
            dispmon_was_on = "Display monitor: on" in r
        # always: if the query reply was lost in monitor traffic, this still stops it
        _command(ser, "dispmon off", "Display monitor:", 1.0)
        time.sleep(0.1)
        # documented precondition for the bridge (esp32_display_firmware_update.md, step 1)
        if _command(ser, "crystal.tec off", "\n", 2.0) is not None:
            print("  crystal.tec off skickat (krav före bryggflashning)")
        print(f"Startar bryggan via {stm_port} ...")
        r = _command(ser, "display_update", "\n", 5.0)
        r = (r or "") + (_read_until(ser, "\n>", 1.0) or "")
        if "ERR" in r or "OK" not in r:
            sys.exit(f"UGN-kortet vägrade display_update: {r.strip() or '(inget svar)'}")
        if _read_until(ser, "relay active", 5.0) is None:
            print("  varning: fick aldrig 'relay active', försöker ändå", file=sys.stderr)
        ser.close()                     # esptool opens the port itself

        print(f"Flashar från {os.path.relpath(out_dir, ROOT)}/ genom bryggan ({BRIDGE_BAUD} baud, tar en stund) ...")
        log_path = os.path.join(out_dir, "upload_bridge.log")
        with open(log_path, "w") as log:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
            verified = 0
            for line in p.stdout:
                log.write(line)
                if "Hash of data verified" in line:
                    verified += 1
                if line.startswith(("Writing at", "Wrote ", "Hash of", "Connecting", "Chip is", "Connected to")) \
                        or "error" in line.lower():
                    print("  " + line.rstrip())
            rc = p.wait()
        if rc == 0 and verified == 0:
            rc = 1
    finally:
        # Always take the display out of its bootloader again, even after a
        # failed flash: a display stuck with GPIO0 low looks dead.
        if not ser.is_open:
            ser = serial.Serial(stm_port, BRIDGE_BAUD, timeout=0.2)
        left = False
        for attempt in range(1, 4):
            ser.reset_input_buffer()
            ser.send_break(duration=0.5)    # BREAK ends the relay (text would be relayed)
            if _read_until(ser, "resuming normal CLI", 3.0) is not None:
                left = True
                break
            print(f"  bryggan svarade inte på BREAK (försök {attempt}/3)", file=sys.stderr)
        if not left:
            print("VARNING: STM32 bekräftade aldrig att bryggan stängdes. Den släpper själv efter 60 s\n"
                  "utan trafik; kör sedan 'display_update_finished' för hand.", file=sys.stderr)
        elif _command(ser, "display_update_finished", "OK", 5.0) is None:
            print("VARNING: displayen bekräftade inte omstarten; kör 'display_update_finished' för hand.",
                  file=sys.stderr)
        else:
            print("  bryggan stängd, displayen startar den nya firmwaren")
        if dispmon_was_on:
            _command(ser, "dispmon on", "Display monitor:", 1.0)
        ser.close()

    if rc != 0:
        sys.exit(f"flashningen misslyckades (esptool {rc}, loggen: {log_path}). "
                 "Displayen är ändå tillbaka i normal uppstart.")
    print(f"  skrivet och verifierat ({verified} segment)")

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--variant", choices=list(VARIANTS), help="hoppa över menyn")
    ap.add_argument("--knob-debug", action="store_true", help="bygg in encoder-diagnostik (-DKNOB_DEBUG), bara usbc/demo")
    ap.add_argument("--ref", help="git-ref att bygga UART-varianten från (standard: main)")
    ap.add_argument("--build-only", action="store_true")
    ap.add_argument("--flash-only", action="store_true", help="flasha senaste bygget av varianten utan att bygga om")
    ap.add_argument("--bridge", action="store_true",
                    help="flasha genom UGN-kortets USB-port (bara uart); displayen sitter kvar på FPC:n")
    ap.add_argument("--usb", action="store_true", help="flasha via displayens egen USB-C (ingen fråga)")
    ap.add_argument("--stm-port", help="UGN-kortets serieport för --bridge (annars letas *Laserfabriken*)")
    ap.add_argument("--port", help="seriell port (Windows: COMx). Annars letas /dev/serial/by-id/*Espressif* (Linux) eller /dev/cu.usbmodem* (macOS)")
    ap.add_argument("--timeout", type=int, default=120, help="sekunder att vänta på bootloadern")
    ap.add_argument("--arduino-cli", help="sökväg till arduino-cli")
    ap.add_argument("--config", help="arduino-cli.yaml att använda (standard: Arduino IDE:s, ~/.arduinoIDE/arduino-cli.yaml)")
    a = ap.parse_args()

    cli = find_arduino_cli(a.arduino_cli, a.config)
    core = check_core(cli)
    print(f"arduino-cli: {' '.join(cli)}\nESP32-kärna: {core}")

    variant = a.variant or choose_variant()
    out_dir = os.path.join(BUILD, variant)
    if a.bridge and a.usb:
        sys.exit("--bridge och --usb utesluter varandra")
    if a.bridge and variant != "uart":
        sys.exit("--bridge fungerar bara med --variant uart (bara UART-firmwaren pratar med UGN-kortet)")
    bridge = a.bridge
    if (variant == "uart" and not a.bridge and not a.usb and not a.port and not a.build_only
            and sys.stdin.isatty()):
        bridge = choose_method()

    if a.flash_only:
        if not os.path.isfile(os.path.join(out_dir, "KnobRGBControl.ino.bin")):
            sys.exit(f"inget bygge för '{variant}' i {out_dir}; kör utan --flash-only")
    else:
        out_dir = build(cli, variant, a.knob_debug, a.ref)

    if a.build_only:
        return

    if bridge:
        stm_port = a.stm_port or find_stm_port()
        if not stm_port:
            sys.exit("hittar inte UGN-kortet (USB 'Laserfabriken'). Anslut det eller ange --stm-port.")
        flash_bridge(cli, out_dir, stm_port)
        print("\nKlart. Displayen sitter kvar på UGN-kortet och ska säga hello inom några sekunder.")
        return

    port = a.port or wait_for_bootloader(a.timeout)
    flash(cli, variant, out_dir, port)

    print("\nKlart.")
    if variant == "usbc":
        print("Flytta displayens USB-C-kabel till SPUD-kortet. Den ska säga hello inom ett par sekunder.")
    elif variant == "uart":
        print("Koppla displayen till UGN via FPC:n (5V + UART0). I det här läget syns displayen på datorn")
        print("när den kör, så nästa omflashning behöver inte BOOT.")
    else:
        print("Demobygget kör utan kort. Displayen syns inte på datorn förrän du flashar om med BOOT nedtryckt.")

if __name__ == "__main__":
    main()
