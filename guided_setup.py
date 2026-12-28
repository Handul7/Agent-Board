"""Install Agent Board step by step: the dashboard, the agents, one board and its Wi-Fi."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

import agent_sources
import firmware_update
import install
from terminal import ask, explain, pick, say


RELEASE = "https://github.com/Handul7/Agent-Board/releases/latest/download/"
TOOLS = install.INSTALL_DIR / "tools"
BACKUPS = install.INSTALL_DIR / "backups"  # Outside state/ and kept by uninstall: a board's original program exists only here.
PACKAGES = "esptool==4.8.1", "pyserial==3.5"  # The last esptool series that runs on Apple's Python 3.9.
FLASH_BOARD = {"16MB": "square", "32MB": "round"}
FLASH_BYTES = {"square": 16 << 20, "round": 32 << 20}
NAMES = {"square": "ESP32-S3-Touch-AMOLED-2.16 (square, 사각형)", "round": "ESP32-S3-Touch-AMOLED-1.75C (round, 원형)"}
# Both partition schemes keep saved Wi-Fi in 0x9000–0xDFFF, so an update must not write there.
SAVED_SETTINGS = 0x9000, 0xE000
CONSOLE = "http://127.0.0.1:8787/"
STATUS = CONSOLE + "api/status"
TAILSCALE_APP = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
LIST_PORTS = ("from serial.tools import list_ports\n"
              "for p in list_ports.comports():\n"
              " if (p.vid, p.pid) == (0x303A, 0x1001) and p.serial_number: print(p.device)")


def tools_python():
    python = TOOLS / "bin" / "python3"
    ready = TOOLS / "packages.txt"
    wanted = "\n".join(PACKAGES)
    if not (python.exists() and ready.exists() and ready.read_text() == wanted):
        say("보드에 펌웨어를 올릴 도구를 받고 있어요.", "Downloading the tools that write the firmware.")
        subprocess.run([sys.executable, "-m", "venv", "--clear", str(TOOLS)], check=True)
        subprocess.run([str(python), "-m", "pip", "install", "--quiet", "--disable-pip-version-check", *PACKAGES], check=True)
        ready.write_text(wanted)
    return str(python)


def find_port(python):
    ports = subprocess.check_output([python, "-c", LIST_PORTS], text=True).split()
    if len(ports) > 1:
        raise RuntimeError(pick("보드를 하나만 연결해 주세요.", "Connect only one board."))
    return ports[0] if ports else None


def detect_board(output):
    """The two models have different flash sizes."""
    found = re.search(r"Detected flash size: (\w+)", output)
    return FLASH_BOARD.get(found.group(1)) if found and "ESP32-S3" in output else None


def detect_mac(output):
    """Names the backup, so each board gets its own program back."""
    found = re.search(r"^MAC:\s*((?:[0-9a-f]{2}:){5}[0-9a-f]{2})\s*$", output, re.M | re.I)
    return found.group(1).lower() if found else None


def identify(python, port):
    probe = subprocess.run([python, "-m", "esptool", "--chip", "esp32s3", "--port", port, "flash_id"],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
    board, mac = detect_board(probe.stdout), detect_mac(probe.stdout)
    if not board or not mac:
        raise RuntimeError(pick("지원하는 보드인지 확인하지 못했어요. BOOT 버튼을 누른 채 USB를 다시 꽂고 실행해 보세요.",
                                "Could not identify a supported board. Hold BOOT while plugging in USB, then run this again."))
    say(f"찾은 보드: {NAMES[board]}", f"Found: {NAMES[board]}")
    return board, mac


def read_flash(python, port, offset, size, path):
    subprocess.run([python, "-m", "esptool", "--chip", "esp32s3", "--port", port, "--baud", "921600",
                    "read_flash", hex(offset), hex(size), str(path)], check=True)
    if path.stat().st_size != size:
        raise RuntimeError(pick("보드의 내용을 끝까지 읽지 못했어요.", "Could not read everything from the board."))


def saved_settings(python, port):
    """Whether this firmware already ran on the board, and whether it has a Wi-Fi network."""
    start, end = SAVED_SETTINGS
    with tempfile.TemporaryDirectory(dir=TOOLS) as folder:  # It can hold a Wi-Fi password, so it is not kept.
        path = Path(folder) / "settings.bin"
        read_flash(python, port, start, end - start, path)
        data = path.read_bytes()
    ours = b"codex-screen\0" in data
    return ours, ours and b"wifi\0" in data


def backup_path(board, mac):
    return BACKUPS / f"{board}-{mac.replace(':', '')}.bin"


def back_up(python, port, board, mac):
    """Keep what a new board came with. Returns False if the user stops here."""
    target = backup_path(board, mac)
    part = target.with_suffix(".part")
    say("처음 연결하는 보드예요. 원래 프로그램을 이 Mac에 먼저 저장해요. 몇 분 걸릴 수 있으니 USB를 빼지 마세요.",
        "This board is new. Saving its original program on this Mac first. This can take a few minutes. Keep USB connected.")
    try:
        BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
        read_flash(python, port, 0, FLASH_BYTES[board], part)
        part.chmod(0o600)
        part.replace(target)
    except (RuntimeError, OSError, subprocess.CalledProcessError) as error:
        print(explain(error), file=sys.stderr)
        return ask("원래 프로그램을 저장하지 못했어요. 저장하지 않고 계속할까요?",
                   "Could not save the original program. Continue without it?", default=False)
    finally:
        part.unlink(missing_ok=True)
    say(f"저장했어요: {target}\n되돌리려면 `python3 remote_setup.py restore`를 실행하세요.",
        f"Saved: {target}\nTo put it back, run `python3 remote_setup.py restore`.")
    return True


def download(name):
    try:
        with urllib.request.urlopen(RELEASE + name, timeout=60) as response:
            return response.read()
    except urllib.error.URLError as error:
        raise RuntimeError(pick("펌웨어를 내려받지 못했어요", "Could not download the firmware") + f": {error}") from None


def firmware(board):
    name = f"agent-board-{board}.bin"
    image = download(name)
    sums = dict(reversed(line.split()) for line in download("SHA256SUMS").decode("ascii").splitlines() if line.strip())
    if sums.get(name) != hashlib.sha256(image).hexdigest():
        raise RuntimeError(pick("펌웨어 파일이 손상됐어요. 다시 실행해 주세요.", "The firmware download is damaged. Run this again."))
    firmware_update.check(board, firmware_update.application(image))
    return image


def parts(image):
    """The image without the area that holds saved settings, as (offset, data)."""
    start, end = SAVED_SETTINGS
    return (0, image[:start]), (end, image[end:])


def flash(python, port, board, image):
    arguments = []
    for offset, data in parts(image):
        path = TOOLS / f"{board}-{offset:x}.bin"
        path.write_bytes(data)
        arguments += [hex(offset), str(path)]
    subprocess.run([python, "-m", "esptool", "--chip", "esp32s3", "--port", port, "--baud", "921600",
                    "write_flash", *arguments], check=True)


def release_port():
    """Our own USB bridges hold the port. The board installer starts the right one again."""
    stopped = []
    for label in (install.LABEL, install.ROUND_LABEL):
        target = f"gui/{os.getuid()}/{label}"
        if subprocess.run([install.LAUNCHCTL, "bootout", target], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode == 0:
            stopped.append(label)
    return stopped


def resume(labels):
    for label in labels:
        plist = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
        if plist.is_file():
            subprocess.run([install.LAUNCHCTL, "bootstrap", f"gui/{os.getuid()}", str(plist)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def setup_board():
    """Returns the board and whether it already knows a Wi-Fi network, or None if nothing was written."""
    python = tools_python()
    port = find_port(python)
    if not port:
        say("연결된 보드가 없어요. USB 데이터 케이블로 연결하고 `python3 remote_setup.py board`를 실행하세요.",
            "No board found. Connect one with a USB data cable and run `python3 remote_setup.py board`.")
        return None
    stopped = release_port()
    try:
        board, mac = identify(python, port)
        if not ask("뒷면의 모델명과 같나요? 펌웨어를 올리면 지금 들어 있는 프로그램이 지워져요.",
                   "Does this match the name on the back? Writing the firmware replaces the program on the board."):
            return None
        image = firmware(board)  # Before the backup, so a failed download costs no waiting.
        ours, has_wifi = saved_settings(python, port)
        if not ours and not backup_path(board, mac).is_file() and not back_up(python, port, board, mac):
            return None
        flash(python, port, board, image)
        time.sleep(4)  # The board restarts and its USB port comes back.
        for attempt in range(10):
            port = find_port(python)
            if port:
                break
            time.sleep(1)
        else:
            raise RuntimeError(pick("보드를 다시 찾지 못했어요. USB를 뺐다 꽂고 실행해 주세요.",
                                "The board did not come back. Reconnect USB and run this again."))
        subprocess.run([python, str(Path(__file__).with_name("install.py")), "--apply", "--board", board,
                        "--board-port", port], check=True)
    finally:
        resume(stopped)
    say("보드 연결이 끝났어요.", "The board is connected.")
    return board, has_wifi


def tailscale_cli():
    return shutil.which("tailscale") or TAILSCALE_APP


def setup_wifi(board, connected, address, enable_address):
    """Offer the way from USB to a charger. Returns the dashboard page to open next."""
    if connected or not ask("USB 없이 충전기에 꽂아 쓰도록 Wi-Fi도 연결할까요? 무료 Tailscale 계정이 필요해요.",
                            "Connect it to Wi-Fi too, so it can run on any charger? This needs a free Tailscale account."):
        return CONSOLE
    page = f"{CONSOLE}#wifi-{board}"
    if not address():
        cli = tailscale_cli()
        try:
            if not Path(cli).exists():
                raise RuntimeError(pick("먼저 Tailscale을 설치하고 로그인하세요: https://tailscale.com/download",
                                        "Install Tailscale and sign in first: https://tailscale.com/download"))
            enable_address(cli)
        except (RuntimeError, ValueError, OSError, subprocess.CalledProcessError) as error:
            print(explain(error), file=sys.stderr)
            say("준비되면 `python3 remote_setup.py tailscale`을 실행하세요. 열리는 대시보드가 다음 단계로 넘어가요.",
                "When it is ready, run `python3 remote_setup.py tailscale`. The dashboard that opens then moves to the next step.")
            return page
    say("보드를 USB에 꽂아 둔 채, 열리는 대시보드에서 Wi-Fi를 고르세요.",
        "Keep the board on USB and choose its Wi-Fi in the dashboard that opens.")
    return page


def add_board(address, enable_address):
    """Returns the dashboard page to open next, or None if no board was set up."""
    result = setup_board()
    return setup_wifi(*result, address, enable_address) if result else None


def open_console(page=CONSOLE):
    subprocess.run(["/usr/bin/open", page], check=False)


def forget_bridge(board, mac):
    """Stop looking for a board that no longer runs this firmware."""
    label = install.ROUND_LABEL if board == "round" else install.LABEL
    plist = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
    if plist.is_file() and mac.encode() in plist.read_bytes().lower():
        plist.unlink()


def restore_board():
    """Write back the program that a board had before Agent Board."""
    python = tools_python()
    port = find_port(python)
    if not port:
        raise RuntimeError(pick("연결된 보드가 없어요. USB 데이터 케이블로 연결하고 다시 실행하세요.",
                                "No board found. Connect one with a USB data cable and run this again."))
    stopped = release_port()
    try:
        board, mac = identify(python, port)
        backup = backup_path(board, mac)
        if not backup.is_file() or backup.stat().st_size != FLASH_BYTES[board]:
            raise RuntimeError(pick("이 Mac에 이 보드의 원래 프로그램이 저장돼 있지 않아요.",
                                    "This Mac has no original program saved for this board."))
        if not ask("원래 프로그램으로 되돌릴까요? 보드에 저장된 Wi-Fi와 설정도 지워져요.",
                   "Put the original program back? This also removes the Wi-Fi and settings saved on the board.", default=False):
            return
        subprocess.run([python, "-m", "esptool", "--chip", "esp32s3", "--port", port, "--baud", "921600",
                        "write_flash", "0x0", str(backup)], check=True)
        forget_bridge(board, mac)
    finally:
        resume(stopped)
    say("원래 프로그램으로 되돌렸어요. 저장한 파일은 그대로 두었어요.",
        "The original program is back. The saved file is kept.")


def connect_agents(connect):
    for source in agent_sources.HOOK_SOURCES:
        if source.settings.parent.is_dir() and not source.registered(install.STATE_DIR):
            if ask(f"{source.product} 상태도 보드에 표시할까요? 설정에 훅을 추가해요.",
                   f"Show {source.product} on the board? This adds hooks to its settings."):
                connect(source)


def console_status(attempts=1):
    """What the dashboard reports, or None. It needs a moment after a restart."""
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(STATUS, timeout=5) as response:
                return json.load(response)
        except (OSError, ValueError):
            if attempt + 1 < attempts:
                time.sleep(1)
    return None


def stage_latest(board):
    """Leave the released firmware for the board to fetch over Wi-Fi."""
    firmware_update.stage_bytes(install.STATE_DIR, board, firmware(board))
    say("보드가 Wi-Fi로 받아 설치하고 재시작해요. 전원을 연결해 두세요.",
        "The board fetches it over Wi-Fi, installs it and restarts. Keep it on power.")


def update_wifi_boards():
    """Offer the released firmware to boards that can fetch it themselves."""
    boards = (console_status(attempts=10) or {}).get("boards", {})
    for board, info in boards.items():
        if info.get("lastMethod") != "wifi" or not (info.get("firmware") or {}).get("supported"):
            continue
        image = firmware_update.application(firmware(board))
        staged = firmware_update.staged(install.STATE_DIR, board)
        if staged and staged["md5"] == hashlib.md5(image).hexdigest():
            say(f"{NAMES[board]}: 최신 펌웨어예요.", f"{NAMES[board]}: the firmware is up to date.")
        elif ask(f"{NAMES[board]}: 최신 펌웨어를 Wi-Fi로 보낼까요?", f"{NAMES[board]}: send the latest firmware over Wi-Fi?"):
            stage_latest(board)


def start(install_console, connect, address, enable_address):
    page = None
    say("1/3 대시보드를 설치해요.", "1/3 Installing the dashboard.")
    install_console()
    say("2/3 에이전트를 연결해요.", "2/3 Connecting your agents.")
    connect_agents(connect)
    say("3/3 보드를 연결해요.", "3/3 Connecting your board.")
    try:
        page = add_board(address, enable_address)
        if not page:
            update_wifi_boards()
    except (RuntimeError, ValueError, OSError, subprocess.CalledProcessError) as error:
        print(explain(error), file=sys.stderr)
        say("대시보드는 설치됐어요. 보드는 나중에 `python3 remote_setup.py board`로 연결하세요.",
            "The dashboard is installed. Connect the board later with `python3 remote_setup.py board`.")
    page = page or CONSOLE
    open_console(page)
    say(f"설치가 끝났어요. 대시보드: {page}", f"Done. Dashboard: {page}")
