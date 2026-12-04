#!/usr/bin/env python3
"""Scheiber NMEA 2000 Gateway Bridge for Victron Cerbo GX.

Publishes:
  1. PGN 127508 (Battery Status) for Port Starter, Starboard Starter, and Generator Starter batteries.
  2. PGN 127501 (Binary Switch Bank Status), bank instance 1, for the ten
     channels of the native switch service (SWITCH_CHANNELS below).
  3. PGN 60928 (ISO Address Claim), PGN 126464 (PGN List), PGN 126996 (Product Information), PGN 126998 (Configuration Information).
Consumes:
  1. PGN 127502 (Binary Switch Bank Control) for bank instance 1 from the
     B&G Zeus3, written to the switch service's /SwitchableOutput/<id>/State.
     Bilge channels are status only: a State write selects MANUAL/OFF, so a
     chartplotter toggle could silently disable AUTO bilge pumping.

The interface must never be the Scheiber bus: startup refuses an interface
equal to the one the scheiber-gx service resolved (/run/scheiber-can-if).

Tank PGN 127505 is deliberately not published here. Venus OS exports the native
tank D-Bus services to NMEA 2000 as Water 0, Fuel 0, and Fuel 1.
"""

import os
import sys
import time
import socket
import struct
import errno

N2K_IF = os.environ.get("N2K_IF", "can1")
PREFERRED_ADDR = 105
DEVICE_UNIQUE_ID = 1380393
MANUFACTURER_CODE = 358  # Victron Energy
DEVICE_FUNCTION = 140    # Binary Event Monitor / Load Controller / Digital Switching
DEVICE_CLASS = 30        # Electrical Distribution
SYSTEM_INSTANCE = 0
INDUSTRY_GROUP = 4       # Marine

# Battery definitions to publish as PGN 127508 (Battery Status)
BATTERY_PGN_DEFS = [
    # instance, dbus_service, name
    (0, "com.victronenergy.battery.scheiber_engine_port", "Port Engine Starter"),
    (1, "com.victronenergy.battery.scheiber_engine_starboard", "Starboard Engine Starter"),
    (2, "com.victronenergy.battery.scheiber_generator_starter", "Generator Starter"),
]

SWITCH_SERVICE = "com.victronenergy.switch.scheiber"
BUSITEM_IFACE = "com.victronenergy.BusItem"
# Bank 1: the NAC-3 autopilot uses bank 0.
SWITCH_BANK_INSTANCE = 1
# NMEA 2000 indicator (0-based; the Zeus shows it as channel index + 1) ->
# switch-service channel id, and whether 127502 commands may change it.
SWITCH_CHANNELS = (
    ("electronics", True),
    ("deck_floodlight", True),
    ("navigation_lights", True),
    ("anchor_light", True),
    ("steaming_light", True),
    ("bilge_port", False),
    ("bilge_starboard", False),
    ("fresh_water_pump", True),
    ("fridge_unit", True),
    ("lighting", True),
)
NUM_SWITCH_CHANNELS = len(SWITCH_CHANNELS)
SWITCH_INDEX_BY_ID = {cid: i for i, (cid, _ctl) in enumerate(SWITCH_CHANNELS)}
SWITCH_REFRESH_SECONDS = 5.0

SCHEIBER_CAN_FILE = os.environ.get("RUNTIME_CAN_FILE", "/run/scheiber-can-if")
SCHEIBER_CAN_WAIT_SECONDS = 30.0

# Linux SocketCAN error-frame definitions from <linux/can/error.h>.
CAN_ERR_FLAG = 0x20000000
CAN_ERR_MASK = 0x1FFFFFFF
CAN_ERR_CRTL = 0x00000004
CAN_ERR_BUSOFF = 0x00000040
CAN_ERR_RESTARTED = 0x00000100
CAN_ERR_CRTL_RX_PASSIVE = 0x10
CAN_ERR_CRTL_TX_PASSIVE = 0x20
CAN_ERR_CRTL_ACTIVE = 0x40
CAN_RAW_ERR_FILTER = getattr(socket, "CAN_RAW_ERR_FILTER", 2)
ERROR_LOG_INTERVAL = 60.0
# Send errors meaning "the network is not there"; pause like ENOBUFS.
LINK_DOWN_ERRNOS = {errno.ENETDOWN, errno.ENETUNREACH, errno.EIO}
# The netdev was unregistered (e.g. a USB adapter unplugged): the socket is
# unbound for good, so exit and let runit restart the service.
DEVICE_GONE_ERRNOS = {errno.ENODEV, errno.ENXIO}
# Received traffic resumes TX at most this often.  Each resume re-claims the
# address, so a controller that keeps failing sends (ENOBUFS while frames
# still arrive) must not cause a claim per received frame.
RESUME_RETRY_SECONDS = 2.0
TRAFFIC_RESUME = "valid CAN traffic received"


def binary_value(val):
    """D-Bus value -> 1, 0 or None (empty/invalid)."""
    if val is None:
        return None
    try:
        return 1 if int(val) == 1 else 0
    except (TypeError, ValueError):
        return None


def switch_state_path(channel_id):
    return "/SwitchableOutput/{}/State".format(channel_id)


def switch_known_path(channel_id):
    return "/SwitchableOutput/{}/Scheiber/Known".format(channel_id)


def switch_channel_from_path(path):
    """'/SwitchableOutput/<id>/State' -> N2K indicator index, else None."""
    parts = str(path).strip("/").split("/")
    if len(parts) == 3 and parts[0] == "SwitchableOutput" and parts[2] == "State":
        return SWITCH_INDEX_BY_ID.get(parts[1])
    return None


def switch_known_channel_from_path(path):
    """'/SwitchableOutput/<id>/Scheiber/Known' -> N2K indicator index, else None."""
    parts = str(path).strip("/").split("/")
    if len(parts) == 4 and parts[0] == "SwitchableOutput" and parts[2:] == ["Scheiber", "Known"]:
        return SWITCH_INDEX_BY_ID.get(parts[1])
    return None
    return None


def check_not_scheiber_interface(iface, runtime_file=None,
                                 wait_seconds=SCHEIBER_CAN_WAIT_SECONDS, sleep=time.sleep,
                                 clock=time.monotonic):
    """Refuse to run NMEA 2000 on the Scheiber bus.

    USB CAN adapters may enumerate differently from boot to boot; the
    scheiber-gx service publishes the Scheiber interface it resolved.  Waits
    up to wait_seconds for that file.  Returns the Scheiber interface name
    (or None if unknown); raises SystemExit if it equals iface.
    """
    runtime_file = runtime_file or SCHEIBER_CAN_FILE
    deadline = clock() + wait_seconds
    while True:
        try:
            with open(runtime_file, "r", encoding="utf-8") as f:
                scheiber = f.read().strip() or None
        except OSError:
            scheiber = None
        if scheiber is not None or clock() >= deadline:
            break
        sleep(1.0)
    if scheiber is None:
        print(
            f"[N2K Bridge] WARNING: {runtime_file} not found; cannot confirm that "
            f"{iface} is not the Scheiber bus",
            flush=True,
        )
    elif scheiber == iface:
        print(
            f"[N2K Bridge] FATAL: {iface} is the Scheiber CAN bus this boot "
            f"({runtime_file}); refusing to transmit NMEA 2000 on it",
            flush=True,
        )
        sleep(10.0)  # runit restarts us; avoid a tight restart loop
        raise SystemExit(1)
    return scheiber


def build_name_u64(uniq_id, mfg_code, dev_inst, dev_func, dev_class, sys_inst, ind_grp):
    name = (uniq_id & 0x1FFFFF)
    name |= ((mfg_code & 0x7FF) << 21)
    name |= ((dev_inst & 0xFF) << 32)
    name |= ((dev_func & 0xFF) << 40)
    name |= ((dev_class & 0x7F) << 49)
    name |= ((sys_inst & 0x0F) << 56)
    name |= ((ind_grp & 0x07) << 60)
    name |= (1 << 63)  # Arbitrary Address Capable
    return name


def encode_pgn127508_battery(inst, voltage_v, seq_id=0):
    v_raw = int(round(float(voltage_v) * 100.0))  # 0.01 V resolution
    return struct.pack(
        "<BHHHB",
        int(inst),
        v_raw,
        0x7FFF,  # Current unavailable
        0xFFFF,  # Temp unavailable
        int(seq_id) & 0xFF
    )


def encode_pgn127501_switch_bank(switch_states, bank_inst=SWITCH_BANK_INSTANCE):
    raw_bits = bytearray(7)
    for i in range(7):
        raw_bits[i] = 0xFF  # Default all 4 switches in this byte to 11 (Not Installed)
        
    for ch in range(min(len(switch_states), NUM_SWITCH_CHANNELS)):
        byte_idx = ch // 4
        bit_offset = (ch % 4) * 2
        if switch_states[ch] is None:
            continue  # unknown: leave 11 (unavailable)
        state = 0x01 if switch_states[ch] == 1 else 0x00
        raw_bits[byte_idx] &= ~(0x03 << bit_offset)
        raw_bits[byte_idx] |= (state << bit_offset)

    return bytes([bank_inst & 0xFF]) + bytes(raw_bits)


def decode_pgn127502_switch_control(payload):
    if len(payload) < 8:
        return 0, {}
    bank_inst = payload[0]
    cmd_bytes = payload[1:8]
    commands = {}
    for ch in range(NUM_SWITCH_CHANNELS):
        byte_idx = ch // 4
        bit_offset = (ch % 4) * 2
        cmd = (cmd_bytes[byte_idx] >> bit_offset) & 0x03
        commands[ch] = cmd
    return bank_inst, commands


def encode_pgn126464_pgn_list(list_type=0):
    """Encode PGN 126464 (PGN List).
    list_type: 0 = Transmit PGN list, 1 = Receive PGN list
    """
    if list_type == 0:
        pgns = [59392, 59904, 60928, 126464, 126996, 126998, 127501, 127508]
    else:
        pgns = [59392, 59904, 127502]
        
    payload = bytearray([list_type & 0xFF])
    for p in pgns:
        payload.extend([p & 0xFF, (p >> 8) & 0xFF, (p >> 16) & 0xFF])
    return bytes(payload)


def encode_pgn126996_product_info(model_id="Scheiber Switch Gateway", sw_ver="v2.0", model_ver="Cerbo GX", serial="HQ23013MZC2"):
    """Encode PGN 126996 Product Information (134 bytes)."""
    n2k_ver = 2101
    prod_code = 358
    
    def pad_str(s, n):
        b = s.encode("ascii", errors="replace")[:n]
        return b.ljust(n, b'\x20')
        
    payload = struct.pack("<HH", n2k_ver, prod_code)
    payload += pad_str(model_id, 32)
    payload += pad_str(sw_ver, 32)
    payload += pad_str(model_ver, 32)
    payload += pad_str(serial, 32)
    payload += bytes([1, 1])  # Cert level = 1, Load Equivalence = 1 LEN
    return payload


def encode_pgn126998_config_info(desc1="Starter Batteries", desc2="10-Ch Digital Switching", mfg_info="Victron / Scheiber Gateway"):
    """Encode PGN 126998 Configuration Information (variable length)."""
    def encode_str_field(s):
        b = s.encode("utf-8", errors="replace")
        return bytes([len(b) + 2, 0x01]) + b
        
    return encode_str_field(desc1) + encode_str_field(desc2) + encode_str_field(mfg_info)


class Nmea2000Bridge:
    def __init__(self, interface=N2K_IF):
        for p in (
            "/opt/victronenergy/dbus-systemcalc-py/ext/velib_python",
            "/opt/victronenergy/velib_python",
        ):
            if os.path.isfile(os.path.join(p, "vedbus.py")):
                sys.path.insert(0, p)
                break

        import dbus
        from dbus.mainloop.glib import DBusGMainLoop
        from gi.repository import GLib

        DBusGMainLoop(set_as_default=True)

        self.dbus = dbus
        self.GLib = GLib
        self.iface = interface
        self.addr = PREFERRED_ADDR
        self.claimed = False
        self.sock = None
        self.bus = dbus.SystemBus()
        
        self.name_u64 = build_name_u64(
            DEVICE_UNIQUE_ID,
            MANUFACTURER_CODE,
            0,
            DEVICE_FUNCTION,
            DEVICE_CLASS,
            SYSTEM_INSTANCE,
            INDUSTRY_GROUP
        )
        self.name_bytes = struct.pack("<Q", self.name_u64)
        
        # None = unknown (published as "unavailable") until read from D-Bus.
        # The switch service publishes State=0 for an output whose physical
        # state it does not know, so /Scheiber/Known gates the State value.
        self.switch_states = [None] * NUM_SWITCH_CHANNELS
        self.switch_values = [None] * NUM_SWITCH_CHANNELS
        self.switch_known = [False] * NUM_SWITCH_CHANNELS
        self.last_battery_pub = 0.0
        self.last_switch_pub = 0.0
        self.last_switch_refresh = 0.0
        self.last_error_log = {}
        self.seq_id = 0
        self.fast_seq = 0
        self.tx_paused = False
        self.tx_paused_since = None
        self.tx_pause_reason = None
        self.tx_skipped = 0
        self.last_resume = float("-inf")
        self.last_resume_log = float("-inf")
        self.resumes_quiet = 0
        
        check_not_scheiber_interface(self.iface)
        self.init_socket()
        self.claim_address(dest=0xFF, verbose=True)
        self.init_dbus_watch()

        # IO_ERR/IO_HUP must be watched: a raw socket on a downed netdev
        # reports POLLERR, and an unwatched condition makes GLib spin.
        self.GLib.io_add_watch(
            self.sock.fileno(),
            self.GLib.IO_IN | self.GLib.IO_ERR | self.GLib.IO_HUP,
            self.on_can_frame,
        )
        self.GLib.timeout_add(500, self.timer_tick)
        print(f"[N2K Bridge] Initialized on {self.iface} with preferred address {self.addr}", flush=True)

    def init_socket(self):
        self.sock = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
        try:
            self.sock.setsockopt(socket.SOL_CAN_RAW, socket.CAN_RAW_LOOPBACK, 1)
            self.sock.setsockopt(socket.SOL_CAN_RAW, socket.CAN_RAW_RECV_OWN_MSGS, 0)
            error_mask = CAN_ERR_CRTL | CAN_ERR_BUSOFF | CAN_ERR_RESTARTED
            self.sock.setsockopt(
                socket.SOL_CAN_RAW,
                CAN_RAW_ERR_FILTER,
                struct.pack("=I", error_mask),
            )
        except Exception:
            pass
        self.sock.bind((self.iface,))
        self.sock.setblocking(False)

    def send_can_frame(self, can_id, payload):
        if self.tx_paused:
            self.tx_skipped += 1
            return False

        can_id |= 0x80000000  # CAN_EFF_FLAG
        dlc = len(payload)
        frame = struct.pack("=IB3x8s", can_id, dlc, payload.ljust(8, b'\xFF'))
        try:
            self.sock.send(frame)
            return True
        except OSError as e:
            if e.errno == errno.ENOBUFS:
                self.pause_transmission("SocketCAN ENOBUFS")
                return False
            if e.errno in DEVICE_GONE_ERRNOS:
                self.exit_for_restart("send failed: {}".format(errno.errorcode.get(e.errno, e.errno)))
                return False
            if e.errno in LINK_DOWN_ERRNOS:
                self.pause_transmission("SocketCAN {}".format(errno.errorcode.get(e.errno, e.errno)))
                return False
            self.log_rate_limited("tx", f"[N2K Bridge] Error sending CAN frame 0x{can_id:08X}: {e}")
            return False
        except Exception as e:
            self.log_rate_limited("tx", f"[N2K Bridge] Error sending CAN frame 0x{can_id:08X}: {e}")
            return False

    def log_rate_limited(self, key, text):
        log = self.__dict__.setdefault("last_error_log", {})
        now = time.monotonic()
        last = log.get(key)
        if last is not None and now - last < ERROR_LOG_INTERVAL:
            return
        log[key] = now
        print(text, flush=True)

    def exit_for_restart(self, reason):
        print(f"[N2K Bridge] FATAL: {self.iface} is gone ({reason}); exiting for runit restart", flush=True)
        os._exit(1)

    def pause_transmission(self, reason):
        """Pause custom TX until SocketCAN reports or delivers healthy traffic."""
        newly_paused = not self.tx_paused
        if newly_paused:
            self.tx_paused = True
            self.tx_paused_since = time.monotonic()
            self.tx_pause_reason = reason
            self.tx_skipped = 0
        # One line per reason per minute, however often the bus flaps.
        self.log_rate_limited(
            "pause:" + reason,
            f"[N2K Bridge] Pausing NMEA 2000 TX on {self.iface}: {reason}; "
            "waiting for healthy CAN traffic",
        )

    def resume_transmission(self, trigger):
        """Resume after a controller-active event or a successfully received frame."""
        if not self.tx_paused:
            return
        now = time.monotonic()
        if trigger == TRAFFIC_RESUME and now - self.last_resume < RESUME_RETRY_SECONDS:
            return
        self.last_resume = now
        paused_for = now - self.tx_paused_since if self.tx_paused_since is not None else 0.0
        verbose = now - self.last_resume_log >= ERROR_LOG_INTERVAL
        if verbose:
            quiet = f" ({self.resumes_quiet} more since the last report)" if self.resumes_quiet else ""
            print(
                f"[N2K Bridge] Resuming NMEA 2000 TX on {self.iface}: {trigger}; "
                f"paused {paused_for:.1f}s, skipped {self.tx_skipped} frame(s){quiet}",
                flush=True,
            )
            self.last_resume_log = now
            self.resumes_quiet = 0
        else:
            self.resumes_quiet += 1
        self.tx_paused = False
        self.tx_paused_since = None
        self.tx_pause_reason = None
        self.tx_skipped = 0
        # A claim sent (or skipped) while the network was down may never have
        # been seen; claim again before publishing from this address.
        self.claim_address(dest=0xFF, verbose=verbose)

    def handle_can_error(self, raw_can_id, payload):
        """Apply TX gating from Linux SocketCAN controller error frames."""
        error_classes = raw_can_id & CAN_ERR_MASK
        if error_classes & CAN_ERR_BUSOFF:
            self.pause_transmission("CAN controller bus-off")
            return

        if error_classes & CAN_ERR_CRTL and len(payload) >= 2:
            controller_state = payload[1]
            if controller_state & (CAN_ERR_CRTL_RX_PASSIVE | CAN_ERR_CRTL_TX_PASSIVE):
                self.pause_transmission("CAN controller error-passive")
            elif controller_state & CAN_ERR_CRTL_ACTIVE:
                self.resume_transmission("CAN controller returned error-active")

    def send_fast_packet(self, pgn, payload_bytes, priority=6, dest=0xFF):
        """Transmit Fast-Packet NMEA 2000 multi-frame PGN."""
        pf = (pgn >> 8) & 0xFF
        dp = (pgn >> 16) & 0x01
        if pf < 240:
            # PDU1 (addressed): keep the data-page bit -- without it PGN
            # 126464 (0x1EE00) goes out as 60928 (0x0EE00), an address claim.
            can_id_base = (priority << 26) | (dp << 24) | (pf << 16) | ((dest & 0xFF) << 8) | self.addr
        else:
            can_id_base = (priority << 26) | (pgn << 8) | self.addr
            
        total_len = len(payload_bytes)
        fast_seq_bits = (self.fast_seq & 0x07) << 5
        self.fast_seq = (self.fast_seq + 1) & 0x07
        
        # Frame 0: [seq | 0, total_len, byte0..byte5]
        first_chunk = payload_bytes[:6]
        f0 = bytes([fast_seq_bits | 0x00, total_len]) + first_chunk
        self.send_can_frame(can_id_base, f0)
        
        # Subsequent frames: [seq | frame_idx, byteN..byteN+6]
        offset = 6
        frame_idx = 1
        while offset < total_len:
            chunk = payload_bytes[offset:offset+7]
            fN = bytes([fast_seq_bits | (frame_idx & 0x1F)]) + chunk
            self.send_can_frame(can_id_base, fN)
            offset += len(chunk)
            frame_idx += 1

    def claim_address(self, dest=0xFF, verbose=False):
        # PGN 60928 (0x00EE00): Priority 6, Broadcast -> 0x18EEFFxx
        can_id = (6 << 26) | (0xEE << 16) | ((dest & 0xFF) << 8) | self.addr
        sent = self.send_can_frame(can_id, self.name_bytes)
        self.claimed = True
        if verbose:
            if sent:
                print(f"[N2K Bridge] Claimed NMEA 2000 address {self.addr} (0x{self.addr:02X}) on {self.iface}", flush=True)
            else:
                # TX is paused (e.g. nothing else powered on the network):
                # resume_transmission() claims again once traffic returns.
                print(f"[N2K Bridge] Address claim for {self.addr} (0x{self.addr:02X}) on {self.iface} "
                      "not sent (TX paused); will claim when the network answers", flush=True)

    def init_dbus_watch(self):
        self.refresh_switch_states()
        # Only the switch service's own PropertiesChanged signals.
        self.bus.add_signal_receiver(
            self.on_dbus_property_change,
            signal_name="PropertiesChanged",
            dbus_interface=BUSITEM_IFACE,
            bus_name=SWITCH_SERVICE,
            path_keyword="path",
        )

    def refresh_switch_states(self):
        """Read every mapped channel; also the fallback for missed signals."""
        changed = False
        for ch, (channel_id, _controllable) in enumerate(SWITCH_CHANNELS):
            try:
                obj = self.bus.get_object(SWITCH_SERVICE, switch_state_path(channel_id))
                self.switch_values[ch] = binary_value(obj.GetValue(dbus_interface=BUSITEM_IFACE))
                known_obj = self.bus.get_object(SWITCH_SERVICE, switch_known_path(channel_id))
                self.switch_known[ch] = binary_value(known_obj.GetValue(dbus_interface=BUSITEM_IFACE)) == 1
            except Exception:
                # Switch service absent or path missing: unknown.
                self.switch_values[ch] = None
                self.switch_known[ch] = False
            changed |= self.update_switch_state(ch)
        self.last_switch_refresh = time.monotonic()
        return changed

    def update_switch_state(self, ch):
        """Recompute the published state of one channel; True if it changed."""
        new_val = self.switch_values[ch] if self.switch_known[ch] else None
        if self.switch_states[ch] == new_val:
            return False
        self.switch_states[ch] = new_val
        return True

    def on_dbus_property_change(self, *args, **kwargs):
        path = kwargs.get("path", "")
        changed = {}
        if len(args) == 3 and isinstance(args[1], dict):
            changed = args[1]
        elif len(args) >= 1 and isinstance(args[0], dict):
            changed = args[0]
            
        if "Value" not in changed:
            return
        ch = switch_channel_from_path(path)
        if ch is not None:
            self.switch_values[ch] = binary_value(changed["Value"])
        else:
            ch = switch_known_channel_from_path(path)
            if ch is None:
                return
            self.switch_known[ch] = binary_value(changed["Value"]) == 1
        if self.update_switch_state(ch):
            new_val = self.switch_states[ch]
            print(f"[N2K Bridge] Switch {SWITCH_CHANNELS[ch][0]} (channel {ch}) -> {new_val}; publishing PGN 127501", flush=True)
            self.publish_switch_bank_status()

    def publish_battery_status(self):
        """Publish PGN 127508 (Battery Status) for each starter battery."""
        for inst, service_name, name in BATTERY_PGN_DEFS:
            try:
                obj = self.bus.get_object(service_name, "/Dc/0/Voltage")
                val = obj.GetValue(dbus_interface="com.victronenergy.BusItem")
                if val is not None and float(val) > 0.0:
                    payload = encode_pgn127508_battery(inst, float(val), self.seq_id)
                    can_id = (6 << 26) | (0x1F214 << 8) | self.addr
                    self.send_can_frame(can_id, payload)
            except Exception:
                pass
        self.seq_id = (self.seq_id + 1) & 0xFF

    def publish_switch_bank_status(self, bank_inst=SWITCH_BANK_INSTANCE):
        """Publish PGN 127501 (Binary Switch Bank Status) for Bank 1 (avoiding NAC-3 Bank 0 collision)."""
        payload = encode_pgn127501_switch_bank(self.switch_states, bank_inst)
        # Standard N2K priority for PGN 127501 is 3 (0x0DF20Dxx)
        can_id = (3 << 26) | (0x1F20D << 8) | self.addr
        self.send_can_frame(can_id, payload)

    def handle_switch_bank_control(self, payload):
        """Handle incoming PGN 127502 (Binary Switch Bank Control) from B&G Zeus3."""
        bank_inst, commands = decode_pgn127502_switch_control(payload)
        # Only our bank: bank 0 belongs to the NAC-3.
        if bank_inst != SWITCH_BANK_INSTANCE:
            return

        for ch, cmd in commands.items():
            # 00 = Turn OFF, 01 = Turn ON, 11 = no change
            if cmd not in (0x00, 0x01):
                continue
            channel_id, controllable = SWITCH_CHANNELS[ch]
            target_state = cmd
            if self.switch_states[ch] == target_state:
                continue
            if not controllable:
                print(f"[N2K Bridge] Ignored N2K command for status-only channel {channel_id} -> {target_state}", flush=True)
                continue
            print(f"[N2K Bridge] Received N2K Switch Bank Control: {channel_id} (channel {ch}) -> {target_state}", flush=True)
            try:
                obj = self.bus.get_object(SWITCH_SERVICE, switch_state_path(channel_id))
                obj.SetValue(self.dbus.Int32(target_state), dbus_interface=BUSITEM_IFACE)
            except Exception as e:
                print(f"[N2K Bridge] Failed to set D-Bus switch {channel_id}: {e}", flush=True)

    def on_can_frame(self, fd, condition):
        if condition & self.GLib.IO_HUP:
            print(f"[N2K Bridge] FATAL: {self.iface} socket hung up; exiting for runit restart", flush=True)
            os._exit(1)
        if condition & self.GLib.IO_ERR:
            # Reading SO_ERROR clears the pending socket error (e.g. ENETDOWN),
            # so poll stops reporting it; pause TX until traffic returns.
            try:
                err = self.sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
            except OSError:
                err = 0
            if err in DEVICE_GONE_ERRNOS:
                self.exit_for_restart("socket error {}".format(errno.errorcode.get(err, err)))
                return False
            self.pause_transmission("socket error {}".format(errno.errorcode.get(err, err)))
            if not condition & self.GLib.IO_IN:
                return True
        try:
            data, _ = self.sock.recvfrom(64)
            if len(data) < 16:
                return True
            raw_can_id, dlc, payload = struct.unpack("=IB3x8s", data[:16])
            if raw_can_id & CAN_ERR_FLAG:
                self.handle_can_error(raw_can_id, payload[:dlc])
                return True

            # Own-message reception is disabled. A valid received frame proves
            # that the physical NMEA network is available again.
            self.resume_transmission(TRAFFIC_RESUME)

            can_id = raw_can_id & 0x1FFFFFFF
            pf = (can_id >> 16) & 0xFF
            ps = (can_id >> 8) & 0xFF
            dp = (can_id >> 24) & 1
            src = can_id & 0xFF
            
            if pf < 240:
                pgn = (dp << 16) | (pf << 8)
                dest = ps
            else:
                pgn = (dp << 16) | (pf << 8) | ps
                dest = 0xFF
                
            # ISO Request (PGN 59904 - 0xEA00)
            if pgn == 59904 and (dest == self.addr or dest == 0xFF):
                if len(payload) >= 3:
                    req_pgn = payload[0] | (payload[1] << 8) | (payload[2] << 16)
                    if req_pgn == 60928:
                        self.claim_address(dest=0xFF)
                    elif req_pgn == 126464:
                        self.send_fast_packet(126464, encode_pgn126464_pgn_list(0), dest=src)
                        self.send_fast_packet(126464, encode_pgn126464_pgn_list(1), dest=src)
                    elif req_pgn == 126996:
                        prod_payload = encode_pgn126996_product_info()
                        self.send_fast_packet(126996, prod_payload, dest=src)
                    elif req_pgn == 126998:
                        cfg_payload = encode_pgn126998_config_info()
                        self.send_fast_packet(126998, cfg_payload, dest=src)
                    elif req_pgn == 127501:
                        self.publish_switch_bank_status()
                    elif req_pgn == 127508:
                        self.publish_battery_status()
                        
            # ISO Address Claim Conflict Check (PGN 60928 - 0xEE00)
            elif pgn == 60928 and src == self.addr:
                if payload[:8] == self.name_bytes:
                    return True
                remote_name = struct.unpack("<Q", payload[:8])[0]
                if remote_name < self.name_u64:
                    self.addr = (self.addr + 1) if self.addr < 250 else 100
                    print(f"[N2K Bridge] Address conflict with 0x{remote_name:016X}; changing address to {self.addr}", flush=True)
                    self.claim_address(dest=0xFF, verbose=True)
                else:
                    # We win (lower NAME has priority): ISO 11783-5 requires
                    # the winner to re-send its claim so the other node moves.
                    print(f"[N2K Bridge] Address {self.addr} contested by weaker NAME 0x{remote_name:016X}; re-claiming", flush=True)
                    self.claim_address(dest=0xFF)
                    
            # PGN 127502 (Binary Switch Bank Control - 0x1F20E)
            elif pgn == 127502 and (dest == self.addr or dest == 0xFF):
                self.handle_switch_bank_control(payload[:8])
                
        except BlockingIOError:
            pass
        except OSError as e:
            # A pending socket error surfaced on recv (e.g. ENETDOWN).
            if e.errno in DEVICE_GONE_ERRNOS:
                self.exit_for_restart("receive failed: {}".format(errno.errorcode.get(e.errno, e.errno)))
                return False
            self.pause_transmission("socket error {}".format(errno.errorcode.get(e.errno, e.errno)))
        except Exception as e:
            self.log_rate_limited("rx", f"[N2K Bridge] Error handling CAN frame: {e!r}")
        return True

    def timer_tick(self):
        now = time.monotonic()

        # Fallback for missed PropertiesChanged signals (e.g. the switch
        # service restarted).  Runs while paused too, so state is current
        # when transmission resumes.
        if now - self.last_switch_refresh >= SWITCH_REFRESH_SECONDS:
            self.refresh_switch_states()

        if self.tx_paused:
            return True
        
        # Publish batteries every 1.0s (1.0 Hz)
        if now - self.last_battery_pub >= 1.0:
            self.publish_battery_status()
            self.last_battery_pub = now
            
        # Publish switch bank status every 1.0s (1.0 Hz)
        if now - self.last_switch_pub >= 1.0:
            self.publish_switch_bank_status()
            self.last_switch_pub = now
            
        return True


def main():
    bridge = Nmea2000Bridge()
    from gi.repository import GLib
    GLib.MainLoop().run()


if __name__ == "__main__":
    main()
