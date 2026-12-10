"""Operating-system specifics. Every platform call lives here so call sites stay neutral."""
import ctypes
from contextlib import contextmanager
from ctypes import wintypes
import os
from pathlib import Path
import platform
import plistlib
import re
import stat
import subprocess
import sys
from i18n import tr

MAC = sys.platform == "darwin"
WINDOWS = os.name == "nt"
MOD = "Command" if MAC else "Control"

DATA = Path(os.environ["LOCALAPPDATA"]) / "ClassicDrop" if WINDOWS else \
    Path.home() / "Library/Application Support/ClassicDrop"
LOGS = DATA / "Logs" if WINDOWS else Path.home() / "Library/Logs/ClassicDrop"
NO_WINDOW = {"creationflags": subprocess.CREATE_NO_WINDOW} if WINDOWS else {}

# Files and folders macOS writes onto volumes; the iPod does not understand them.
JUNK_DIRS = {".Spotlight-V100", ".fseventsd", ".Trashes", ".TemporaryItems"}


def os_label():
    return f"macOS {platform.mac_ver()[0]}" if MAC else tr("Windows {value}（{value2}）", value=platform.release(), value2=platform.version())


def ui_language():
    """"zh" when the system shows Chinese, else "en"."""
    if WINDOWS:
        # Primary language of the Windows display language; 0x04 is Chinese (simplified and traditional).
        return "zh" if ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3FF == 0x04 else "en"
    if MAC:
        try:
            result = subprocess.run(["defaults", "read", "-g", "AppleLanguages"], capture_output=True,
                                    text=True, timeout=5)
            first = re.search(r'"?([A-Za-z]{2,3})[-_A-Za-z]*"?', result.stdout or "")
            if first:
                return "zh" if first.group(1).lower() == "zh" else "en"
        except (OSError, subprocess.SubprocessError):
            pass
    lang = os.environ.get("LC_ALL") or os.environ.get("LC_MESSAGES") or os.environ.get("LANG") or ""
    return "zh" if lang.lower().startswith("zh") else "en"


def powershell(command, timeout=120):
    ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    return subprocess.run([str(ps), "-NoProfile", "-NonInteractive", "-Command", command],
                          capture_output=True, timeout=timeout, **NO_WINDOW)


def flush_to_disk(fd):
    """Make what has been written to fd survive a power cut.

    On macOS fsync only hands the data to the drive, which may keep it in its own cache; F_FULLFSYNC asks the
    drive to write it out. Some file systems and USB bridges refuse that request, and then fsync is the best
    there is.
    """
    if MAC:
        import fcntl
        try:
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
            return
        except OSError:
            pass
    os.fsync(fd)


def junk_file(name):
    return name.startswith("._") or name == ".DS_Store"


def open_folder(path):
    if WINDOWS:
        os.startfile(path)
    else:
        subprocess.run(["open", str(path)], check=False)


def volumes():
    """Drive letters on Windows, real mount points under /Volumes on macOS."""
    if WINDOWS:
        return [Path(d) for d in os.listdrives() if ctypes.windll.kernel32.GetDriveTypeW(d) in (2, 3)]
    try:
        return [p for p in Path("/Volumes").iterdir()
                if p.is_dir() and os.path.ismount(p) and os.path.realpath(p) != "/"]
    except OSError:
        return []


def is_volume_root(root):
    return root == Path(root.anchor) if WINDOWS else os.path.ismount(root)


def is_readonly(stat_result):
    if WINDOWS:
        return bool(stat_result.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY)
    return not stat_result.st_mode & stat.S_IWUSR


class _DeviceNumber(ctypes.Structure):
    _fields_ = [("DeviceType", wintypes.DWORD), ("DeviceNumber", wintypes.DWORD), ("PartitionNumber", wintypes.DWORD)]


class _InterfaceData(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("InterfaceClassGuid", ctypes.c_byte * 16), ("Flags", wintypes.DWORD),
                ("Reserved", ctypes.c_size_t)]


class _DevInfoData(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("ClassGuid", ctypes.c_byte * 16), ("DevInst", wintypes.DWORD),
                ("Reserved", ctypes.c_size_t)]


# {53F56307-B6BF-11D0-94F2-00A0C91EFB8B}, the device interface class of disks, in memory order.
_DISK_INTERFACE = bytes.fromhex("0763f553bfb6d01194f200a0c91efb8b")
_USB_NODE = re.compile(r"USB\\VID_([0-9A-F]{4})&PID_[0-9A-F]{4}\\[^\\]+", re.I)


def _native_disk_ids(drive):
    """What _windows_disk_ids returns, asked of Windows directly instead of through PowerShell and WMI.

    Returns None when Windows does not say, so that the caller can fall back. Nothing is read from the disk:
    the handles are opened without access rights, which is enough to ask the storage stack about it.
    """
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    setup = ctypes.WinDLL("setupapi", use_last_error=True)
    cfg = ctypes.WinDLL("cfgmgr32")
    kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.DeviceIoControl.argtypes = (wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                       ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    setup.SetupDiGetClassDevsW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR, wintypes.HWND, wintypes.DWORD)
    setup.SetupDiGetClassDevsW.restype = ctypes.c_void_p
    setup.SetupDiEnumDeviceInterfaces.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                                                  ctypes.c_void_p)
    setup.SetupDiGetDeviceInterfaceDetailW.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                                       wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p)
    setup.SetupDiDestroyDeviceInfoList.argtypes = (ctypes.c_void_p,)
    cfg.CM_Get_Device_IDW.argtypes = (wintypes.DWORD, wintypes.LPWSTR, wintypes.ULONG, wintypes.ULONG)
    cfg.CM_Get_Parent.argtypes = (ctypes.POINTER(wintypes.DWORD), wintypes.DWORD, wintypes.ULONG)
    invalid = wintypes.HANDLE(-1).value

    def device_number(path):
        handle = kernel.CreateFileW(path, 0, 3, None, 3, 0, None)
        if handle in (invalid, None):
            return None, None
        try:
            number, returned = _DeviceNumber(), wintypes.DWORD()
            if not kernel.DeviceIoControl(handle, 0x2D1080, None, 0, ctypes.byref(number), ctypes.sizeof(number),
                                          ctypes.byref(returned), None):
                return None, None
            # STORAGE_PROPERTY_QUERY for StorageDeviceProperty; the answer is a STORAGE_DEVICE_DESCRIPTOR.
            query = (ctypes.c_byte * 12)()
            reply = (ctypes.c_char * 1024)()
            serial = ""
            if kernel.DeviceIoControl(handle, 0x2D1400, query, 12, reply, 1024, ctypes.byref(returned), None):
                offset = int.from_bytes(bytes(reply[24:28]), "little")
                if 0 < offset < returned.value:
                    serial = bytes(reply[offset:returned.value]).split(b"\0", 1)[0].decode("ascii", "ignore").strip()
            return (number.DeviceType, number.DeviceNumber), serial
        finally:
            kernel.CloseHandle(handle)

    def instance_id(node):
        buffer = ctypes.create_unicode_buffer(512)
        return buffer.value if cfg.CM_Get_Device_IDW(node, buffer, len(buffer), 0) == 0 else None

    wanted, serial = device_number(f"\\\\.\\{drive}")
    if wanted is None:
        return None
    guid = (ctypes.c_byte * 16).from_buffer_copy(_DISK_INTERFACE)
    devices = setup.SetupDiGetClassDevsW(ctypes.byref(guid), None, None, 0x12)  # present device interfaces
    if devices in (None, invalid):
        return None
    disk = None
    try:
        index = 0
        while disk is None:
            interface = _InterfaceData(cbSize=ctypes.sizeof(_InterfaceData))
            if not setup.SetupDiEnumDeviceInterfaces(devices, None, ctypes.byref(guid), index, ctypes.byref(interface)):
                break
            index += 1
            needed = wintypes.DWORD()
            setup.SetupDiGetDeviceInterfaceDetailW(devices, ctypes.byref(interface), None, 0, ctypes.byref(needed), None)
            if needed.value < 8:
                continue
            detail = ctypes.create_string_buffer(needed.value)
            # SP_DEVICE_INTERFACE_DETAIL_DATA_W: a DWORD size, then the path. Its size counts the padding.
            ctypes.memmove(detail, ctypes.byref(wintypes.DWORD(8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6)), 4)
            info = _DevInfoData(cbSize=ctypes.sizeof(_DevInfoData))
            if not setup.SetupDiGetDeviceInterfaceDetailW(devices, ctypes.byref(interface), detail, needed,
                                                          None, ctypes.byref(info)):
                continue
            path = ctypes.wstring_at(ctypes.addressof(detail) + 4)
            if device_number(path)[0] == wanted:
                disk = info.DevInst
    finally:
        setup.SetupDiDestroyDeviceInfoList(devices)
    if disk is None:
        return None
    first = instance_id(disk)
    if first is None:
        return None

    def parent_of(node):
        parent = wintypes.DWORD()
        return None if cfg.CM_Get_Parent(ctypes.byref(parent), node, 0) else parent.value

    found = [value for value in (serial, first) if value]
    apple = _apple_usb_ancestor(disk, instance_id, parent_of)
    return tuple(found + ([apple] if apple else []))


def _apple_usb_ancestor(node, instance_id, parent_of, hops=12):
    """Walk up the device tree from node to the first USB device; its instance ID if Apple made it, else None.

    Interfaces of a composite device (…&MI_00) are passed over; any other USB device ends the walk, so that an
    iPod behind a hub or a card reader is not mistaken for the hub's own identity.
    """
    for _ in range(hops):
        current = instance_id(node) if node is not None else None
        if current is None:
            return None
        usb = _USB_NODE.fullmatch(current)
        if usb:
            return current if usb[1].upper() == "05AC" else None
        node = parent_of(node)
    return None


def _windows_disk_ids(drive):
    """Serial number and USB ancestors of the drive."""
    if not re.fullmatch(r"[A-Z]:", drive, re.I):
        return ()
    try:
        native = _native_disk_ids(drive)
    except (OSError, ValueError, AttributeError):
        native = None
    # An iPod disk without its Apple USB parent would turn the iPod read-only; then WMI gets its say as well.
    ipod_without_parent = native and any("VEN_APPLE&PROD_IPOD" in value.upper() for value in native) and not any(
        _USB_NODE.fullmatch(value) for value in native)
    if native and not ipod_without_parent:
        return native
    return _powershell_disk_ids(drive) or native or ()


def _powershell_disk_ids(drive):
    """The same through WMI, for when Windows does not answer _native_disk_ids. Can take seconds."""
    query = f"""$v = Get-CimInstance Win32_LogicalDisk -Filter "DeviceID='{drive}'"\n""" + r"""
$p = Get-CimAssociatedInstance -InputObject $v -Association Win32_LogicalDiskToPartition
if (@($p).Count -ne 1 -or !$p) { return }
$d = Get-CimAssociatedInstance -InputObject $p -Association Win32_DiskDriveToDiskPartition
if (@($d).Count -ne 1 -or !$d) { return }
$d.SerialNumber
$d.PNPDeviceID
$node = $d.PNPDeviceID
if ($node -isnot [string]) { return }
for ($hop = 0; $node -and $hop -lt 12; $hop++) {
    if ($node -match '^USB\\VID_([0-9A-F]{4})&PID_[0-9A-F]{4}\\([^\\]+)$') {
        if ($Matches[1] -eq '05AC') { $node }
        break
    }
    $node = (Get-PnpDeviceProperty -InstanceId $node -KeyName 'DEVPKEY_Device_Parent' -ErrorAction SilentlyContinue).Data
}
"""
    try:
        output = powershell(query, timeout=12).stdout
    except subprocess.TimeoutExpired as exc:
        # The disk identifiers may already have arrived while Windows was resolving a parent.
        output = exc.stdout or b""
    except OSError:
        return ()
    return tuple(line.strip() for line in output.decode("ascii", "ignore").splitlines() if line.strip())


_XML_CTRL_RE = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_HEX_INT_RE = re.compile(r"0x([0-9a-f]+)", re.I)


def _loads_plist(raw):
    """Parse binary or XML plist bytes, stripping illegal XML 1.0 control bytes from dirty USB descriptors."""
    if not raw:
        return None
    try:
        return plistlib.loads(raw)
    except Exception:
        if b"<plist" not in raw:
            return None
        cleaned = _XML_CTRL_RE.sub(b"", raw)
        try:
            return plistlib.loads(cleaned)
        except Exception:
            return None


def _parse_usb_int(value):
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.lower() == "apple_vendor_id":
            return 0x05AC
        match = _HEX_INT_RE.search(text)
        if match:
            return int(match.group(1), 16)
        if text.isdigit():
            return int(text)
    return None


def _bsd_names(node):
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("BSD Name", "bsd_name") and isinstance(value, str) and value:
                yield value
            else:
                yield from _bsd_names(value)
    elif isinstance(node, list):
        for item in node:
            yield from _bsd_names(item)


def _mac_usb_identity(node):
    """Return (product_int, serial_str) when node is an Apple USB device (VID 0x05AC), else None."""
    if not isinstance(node, dict):
        return None
    vendor = _parse_usb_int(
        node.get("idVendor") if "idVendor" in node else (
            node.get("USB Vendor ID") if "USB Vendor ID" in node else node.get("vendor_id")
        )
    )
    if vendor != 0x05AC:
        return None
    product = _parse_usb_int(
        node.get("idProduct") if "idProduct" in node else (
            node.get("USB Product ID") if "USB Product ID" in node else node.get("product_id")
        )
    )
    serial = (
        node.get("USB Serial Number")
        or node.get("kUSBSerialNumberString")
        or node.get("Serial Number")
        or node.get("serial_num")
    )
    if isinstance(serial, str):
        serial = serial.strip()
    if product is not None and serial:
        return product, serial
    return None


def _find_deepest_apple_usb(node, target_disks):
    """Recursively locate the deepest Apple USB device whose subtree contains any BSD name in target_disks.

    Searching children before the parent ensures an iPod plugged through a USB-C hub, dock, or Apple multiport
    adapter always resolves to the iPod itself rather than the upstream hub/adapter.
    """
    if isinstance(node, list):
        for item in node:
            hit = _find_deepest_apple_usb(item, target_disks)
            if hit is not None:
                return hit
        return None
    if not isinstance(node, dict):
        return None
    for value in node.values():
        if isinstance(value, (dict, list)):
            hit = _find_deepest_apple_usb(value, target_disks)
            if hit is not None:
                return hit
    ident = _mac_usb_identity(node)
    if ident is not None and (target_disks & set(_bsd_names(node))):
        return ident
    return None


def _collect_apple_usb_devices(node, out):
    if isinstance(node, list):
        for item in node:
            _collect_apple_usb_devices(item, out)
        return
    if not isinstance(node, dict):
        return
    ident = _mac_usb_identity(node)
    if ident is not None:
        product, serial = ident
        out.append((f"{product:04X}", serial, frozenset(_bsd_names(node))))
    for value in node.values():
        if isinstance(value, (dict, list)):
            _collect_apple_usb_devices(value, out)


def _mac_ioreg_trees():
    """Yield parsed IORegistry USB trees across IOUSBHostDevice, IOUSBDevice and the IOUSB plane."""
    for cmd in (
        ["ioreg", "-a", "-r", "-c", "IOUSBHostDevice", "-l"],
        ["ioreg", "-a", "-r", "-c", "IOUSBDevice", "-l"],
        ["ioreg", "-p", "IOUSB", "-a", "-l"],
    ):
        try:
            output = subprocess.run(cmd, capture_output=True, timeout=12).stdout
            tree = _loads_plist(output)
        except Exception:
            continue
        if tree:
            yield tree


def _mac_usb_ids():
    """First non-empty parsed IOUSBHostDevice/IOUSBDevice plist tree (kept for compatibility)."""
    for tree in _mac_ioreg_trees():
        return tree
    return ()


def _mac_profiler_trees():
    """Fallback USB trees from macOS system_profiler (covers USB4/USB-C hosts on macOS 15/26)."""
    for dtype in ("SPUSBDataType", "SPUSBHostDataType"):
        try:
            output = subprocess.run(["system_profiler", dtype, "-xml"],
                                    capture_output=True, timeout=15).stdout
            tree = _loads_plist(output)
        except Exception:
            continue
        if tree:
            yield tree


def mac_usb_apple_devices():
    """List online Apple USB devices as (pid_hex, serial, bsd_names) on macOS for cryptographic fallback."""
    if not MAC:
        return ()
    found = []
    seen = set()
    for source in (_mac_ioreg_trees, _mac_profiler_trees):
        for tree in source():
            batch = []
            _collect_apple_usb_devices(tree, batch)
            for pid_hex, serial, bsds in batch:
                key = (pid_hex, serial.casefold())
                if key not in seen:
                    seen.add(key)
                    found.append((pid_hex, serial, bsds))
    return tuple(found)


def _mac_disk_ids(root):
    """('DISK:diskN', 'USB\\VID_05AC&PID_xxxx\\\\<serial>') so the Windows parsers work unchanged."""
    try:
        info = subprocess.run(["diskutil", "info", "-plist", str(root)],
                              capture_output=True, timeout=12).stdout
        parsed = _loads_plist(info) or {}
    except Exception:
        return ()
    if not isinstance(parsed, dict):
        return ()
    whole = parsed.get("ParentWholeDisk") or parsed.get("DeviceIdentifier")
    dev_id = parsed.get("DeviceIdentifier")
    if not whole:
        return ()
    targets = {x for x in (whole, dev_id) if isinstance(x, str) and x}
    for source in (_mac_ioreg_trees, _mac_profiler_trees):
        for tree in source():
            hit = _find_deepest_apple_usb(tree, targets)
            if hit is not None:
                product, serial = hit
                return (f"DISK:{whole}", f"USB\\VID_05AC&PID_{product:04X}\\{serial}")
    return (f"DISK:{whole}",)


def volume_ids(root):
    """Hardware identifiers of the disk holding root; empty when it cannot be told."""
    if not is_volume_root(root):
        return ()
    return _windows_disk_ids(root.drive) if WINDOWS else _mac_disk_ids(root)


def _request_usb_eject(instance):
    cfg = ctypes.WinDLL("cfgmgr32")
    locate = cfg.CM_Locate_DevNodeW
    locate.argtypes = (ctypes.POINTER(wintypes.DWORD), wintypes.LPCWSTR, wintypes.ULONG)
    locate.restype = wintypes.ULONG
    node = wintypes.DWORD()
    if locate(ctypes.byref(node), instance, 0):
        raise OSError(tr("Windows 已找不到这台 iPod，请刷新设备。"))
    request = cfg.CM_Request_Device_EjectW
    request.argtypes = (wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR, wintypes.ULONG, wintypes.ULONG)
    request.restype = wintypes.ULONG
    veto = wintypes.DWORD()
    name = ctypes.create_unicode_buffer(260)
    status = request(node, ctypes.byref(veto), name, len(name), 0)
    if status:
        detail = tr("（{value}）", value=name.value) if name.value else tr("（Windows 代码 0x{status:02X}）", status=status)
        raise OSError(tr("Windows 未能安全弹出 iPod") + detail + tr("。请保持连接，关闭占用设备的窗口或程序后重试。"))


def eject_device(instance, disk_ids):
    if WINDOWS:
        _request_usb_eject(instance)
        return
    whole = next((i.split(":", 1)[1] for i in disk_ids if i.startswith("DISK:")), None)
    if not whole:
        raise OSError(tr("无法确定这台 iPod 的磁盘，请刷新设备。"))
    proc = subprocess.run(["diskutil", "eject", whole], capture_output=True, text=True, timeout=30)
    if proc.returncode:
        detail = (proc.stderr or proc.stdout).strip()
        raise OSError(tr("macOS 未能安全推出 iPod") + (tr("（{detail}）", detail=detail) if detail else "")
                      + tr("。请保持连接，关闭占用设备的窗口或程序后重试。"))


class _PassThrough(ctypes.Structure):
    _fields_ = [("Length", ctypes.c_ushort), ("ScsiStatus", ctypes.c_ubyte), ("PathId", ctypes.c_ubyte),
                ("TargetId", ctypes.c_ubyte), ("Lun", ctypes.c_ubyte), ("CdbLength", ctypes.c_ubyte),
                ("SenseInfoLength", ctypes.c_ubyte), ("DataIn", ctypes.c_ubyte), ("DataTransferLength", ctypes.c_ulong),
                ("TimeOutValue", ctypes.c_ulong), ("DataBufferOffset", ctypes.c_size_t), ("SenseInfoOffset", ctypes.c_ulong),
                ("Cdb", ctypes.c_ubyte * 16)]


class _Inquiry(ctypes.Structure):
    _fields_ = [("header", _PassThrough), ("sense", ctypes.c_ubyte * 32), ("data", ctypes.c_ubyte * 255)]


def scsi_sysinfo(drive):
    """The device description an iPod returns over SCSI INQUIRY, as iTunes reads it. No data is written."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                   wintypes.DWORD, wintypes.HANDLE]
    kernel.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p,
                                       wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    # Pass-through needs a handle opened for reading and writing, even for a command that only reads.
    handle = kernel.CreateFileW("//./" + drive, 0xC0000000, 3, None, 3, 0, None)
    if handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())

    def page(number):
        packet = _Inquiry()
        head = packet.header
        head.Length, head.CdbLength, head.SenseInfoLength, head.DataIn = ctypes.sizeof(_PassThrough), 6, 32, 1
        head.DataTransferLength, head.TimeOutValue = 255, 5
        head.DataBufferOffset, head.SenseInfoOffset = _Inquiry.data.offset, _Inquiry.sense.offset
        head.Cdb[:6] = (0x12, 1, number, 0, 255, 0)
        returned = wintypes.DWORD()
        if not kernel.DeviceIoControl(handle, 0x4D004, ctypes.byref(packet), ctypes.sizeof(packet), ctypes.byref(packet),
                                      ctypes.sizeof(packet), ctypes.byref(returned), None):
            raise ctypes.WinError(ctypes.get_last_error())
        if head.ScsiStatus:
            raise OSError(f"SCSI status {head.ScsiStatus}")
        raw = bytes(packet.data)
        return raw[4:4 + raw[3]]

    try:
        return b"".join(page(number) for number in page(0xC0) if number >= 0xC2)
    finally:
        kernel.CloseHandle(handle)


@contextmanager
def lock_file(lock_path, db_path):
    """Exclusive hold on iTunesLock plus a read reference on the DB; yields release_database()."""
    if WINDOWS:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.CreateFileW(str(lock_path), 0xC0000000, 0, None, 4, 0x80, None)
        if handle == wintypes.HANDLE(-1).value:
            detail = ctypes.WinError(ctypes.get_last_error())
            raise OSError(tr("无法锁定 iPod。请关闭其他传歌软件，并检查磁盘写入权限。\n{detail}", detail=detail))
        db_handle = kernel.CreateFileW(str(db_path), 0x80000000, 5, None, 3, 0x80, None)
        invalid = wintypes.HANDLE(-1).value

        def release_database():
            nonlocal db_handle
            if db_handle != invalid:
                kernel.CloseHandle(db_handle)
                db_handle = invalid
        try:
            if db_handle == invalid:
                raise OSError(tr("曲库正在被其他软件写入，或设备已断开。"))
            yield release_database
        finally:
            release_database()
            kernel.CloseHandle(handle)
        return
    import fcntl
    try:
        handle = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError as exc:
        raise OSError(tr("无法锁定 iPod。请关闭其他传歌软件，并检查磁盘写入权限。\n{exc}", exc=exc)) from exc
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(handle)
        raise OSError(tr("无法锁定 iPod。请关闭其他传歌软件，并检查磁盘写入权限。\n{exc}", exc=exc)) from exc
    try:
        db_handle = open(db_path, "rb")
    except OSError as exc:
        os.close(handle)
        raise OSError(tr("曲库正在被其他软件写入，或设备已断开。")) from exc
    released = False

    def release_database():
        nonlocal released
        if not released:
            db_handle.close()
            released = True
    try:
        yield release_database
    finally:
        release_database()
        os.close(handle)
