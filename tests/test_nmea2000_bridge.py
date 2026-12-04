import contextlib
import errno
import importlib.util
import io
import struct
import tempfile
import types
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BRIDGE_PATH = ROOT / "cerbo" / "nmea2000_bridge.py"
spec = importlib.util.spec_from_file_location("nmea2000_bridge", BRIDGE_PATH)
n2k_bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(n2k_bridge)

GLIB = types.SimpleNamespace(IO_IN=1, IO_ERR=8, IO_HUP=16)


def decode_id(raw_id):
    """CAN ID -> (priority, pgn, dest, src) as an NMEA 2000 receiver sees it."""
    can_id = raw_id & 0x1FFFFFFF
    prio = (can_id >> 26) & 0x7
    dp = (can_id >> 24) & 1
    pf = (can_id >> 16) & 0xFF
    ps = (can_id >> 8) & 0xFF
    if pf < 240:
        return prio, (dp << 16) | (pf << 8), ps, can_id & 0xFF
    return prio, (dp << 16) | (pf << 8) | ps, 0xFF, can_id & 0xFF


class SendSocket:
    def __init__(self, send_error=None):
        self.send_error = send_error
        self.frames = []
        self.so_error = 0

    def send(self, frame):
        self.frames.append(frame)
        if self.send_error is not None:
            raise self.send_error
        return len(frame)

    def getsockopt(self, level, opt):
        err, self.so_error = self.so_error, 0
        return err

    def recvfrom(self, size):
        raise BlockingIOError()

    def sent(self):
        out = []
        for frame in self.frames:
            raw_id, dlc, data = struct.unpack("=IB3x8s", frame)
            out.append((decode_id(raw_id), data[:dlc]))
        return out


class FakeBusItem:
    def __init__(self, bus, path):
        self.bus, self.path = bus, path

    def GetValue(self, dbus_interface=None):
        if self.path not in self.bus.values:
            raise Exception("UnknownObject " + self.path)
        return self.bus.values[self.path]

    def SetValue(self, value, dbus_interface=None):
        self.bus.writes.append((self.path, int(value)))
        return 0


class FakeBus:
    def __init__(self, values=None):
        self.values = dict(values or {})
        self.writes = []

    def get_object(self, service, path):
        assert service == n2k_bridge.SWITCH_SERVICE
        return FakeBusItem(self, path)


def make_bridge(sock=None, bus=None):
    bridge = n2k_bridge.Nmea2000Bridge.__new__(n2k_bridge.Nmea2000Bridge)
    bridge.sock = sock or SendSocket()
    bridge.iface = "can1"
    bridge.addr = n2k_bridge.PREFERRED_ADDR
    bridge.name_u64 = n2k_bridge.build_name_u64(1380393, 358, 0, 140, 30, 0, 4)
    bridge.name_bytes = struct.pack("<Q", bridge.name_u64)
    bridge.claimed = False
    bridge.tx_paused = False
    bridge.tx_paused_since = None
    bridge.tx_pause_reason = None
    bridge.tx_skipped = 0
    bridge.last_resume = float("-inf")
    bridge.last_resume_log = float("-inf")
    bridge.resumes_quiet = 0
    bridge.last_error_log = {}
    bridge.fast_seq = 0
    bridge.switch_states = [None] * n2k_bridge.NUM_SWITCH_CHANNELS
    bridge.switch_values = [None] * n2k_bridge.NUM_SWITCH_CHANNELS
    bridge.switch_known = [False] * n2k_bridge.NUM_SWITCH_CHANNELS
    bridge.last_switch_refresh = 0.0
    bridge.bus = bus or FakeBus()
    bridge.dbus = types.SimpleNamespace(Int32=int)
    bridge.GLib = GLIB
    return bridge


def frame(pgn, src, payload, dest=0xFF, prio=6):
    pf = (pgn >> 8) & 0xFF
    dp = (pgn >> 16) & 1
    if pf < 240:
        can_id = (prio << 26) | (dp << 24) | (pf << 16) | (dest << 8) | src
    else:
        can_id = (prio << 26) | (pgn << 8) | src
    return struct.pack("=IB3x8s", can_id | 0x80000000, len(payload), payload.ljust(8, b"\xff"))


def receive(bridge, raw):
    bridge.sock.recvfrom = lambda size: (raw, None)
    with contextlib.redirect_stdout(io.StringIO()) as out:
        bridge.on_can_frame(None, GLIB.IO_IN)
    return out.getvalue()


def bank_payload(bank, commands):
    """127502 payload: 2-bit fields, 3 = no change."""
    fields = bytearray(b"\xff" * 7)
    for ch, cmd in commands.items():
        fields[ch // 4] &= ~(0x03 << ((ch % 4) * 2)) & 0xFF
        fields[ch // 4] |= cmd << ((ch % 4) * 2)
    return bytes([bank]) + bytes(fields)


class TestEncoders(unittest.TestCase):
    def test_build_name_u64(self):
        name = n2k_bridge.build_name_u64(1380393, 358, 0, 140, 30, 0, 4)
        self.assertEqual(len(struct.pack("<Q", name)), 8)
        self.assertEqual(name & 0x1FFFFF, 1380393)
        self.assertEqual((name >> 21) & 0x7FF, 358)
        self.assertEqual((name >> 40) & 0xFF, 140)
        self.assertEqual((name >> 49) & 0x7F, 30)
        self.assertEqual((name >> 63) & 0x01, 1)

    def test_encode_pgn127508_battery(self):
        payload = n2k_bridge.encode_pgn127508_battery(1, 13.3, 42)
        self.assertEqual(
            struct.unpack("<BHHHB", payload), (1, 1330, 0x7FFF, 0xFFFF, 42)
        )

    def test_encode_pgn127501_switch_bank(self):
        states = [0] * n2k_bridge.NUM_SWITCH_CHANNELS
        states[0] = 1
        states[2] = 1
        states[7] = 1
        payload = n2k_bridge.encode_pgn127501_switch_bank(states)
        self.assertEqual(len(payload), 8)
        self.assertEqual(payload[0], 1)  # bank 1 by default
        self.assertEqual(payload[1], 0b00010001)
        self.assertEqual(payload[2], 0b01000000)
        # Channels 10..27 are not installed: 11.
        self.assertEqual(payload[3] & 0xF0, 0xF0)
        self.assertEqual(payload[4:], b"\xff" * 4)

    def test_unknown_switch_state_is_unavailable(self):
        states = [None] * n2k_bridge.NUM_SWITCH_CHANNELS
        states[1] = 1
        payload = n2k_bridge.encode_pgn127501_switch_bank(states)
        self.assertEqual(payload[1], 0b11110111)

    def test_decode_pgn127502_switch_control(self):
        payload = bytes([0x01, 0xF1, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF])
        bank, commands = n2k_bridge.decode_pgn127502_switch_control(payload)
        self.assertEqual(bank, 1)
        self.assertEqual([commands[i] for i in (0, 1, 2, 3, 7)], [1, 0, 3, 3, 3])

    def test_encode_pgn126996_product_info(self):
        payload = n2k_bridge.encode_pgn126996_product_info("Scheiber Gateway", "v2.0", "Cerbo GX", "HQ123")
        self.assertEqual(len(payload), 134)
        self.assertEqual(struct.unpack("<HH", payload[:4]), (2101, 358))
        self.assertEqual(payload[4:20].decode("ascii").strip(), "Scheiber Gateway")

    def test_encode_pgn126998_config_info(self):
        self.assertTrue(n2k_bridge.encode_pgn126998_config_info("A", "B", "C"))

    def test_encode_pgn126464_pgn_list(self):
        tx_list = n2k_bridge.encode_pgn126464_pgn_list(0)
        self.assertEqual(tx_list[0], 0)
        self.assertEqual(len(tx_list), 1 + 8 * 3)
        tx_pgns = {
            tx_list[i] | (tx_list[i + 1] << 8) | (tx_list[i + 2] << 16)
            for i in range(1, len(tx_list), 3)
        }
        self.assertNotIn(127505, tx_pgns)
        self.assertTrue({127501, 127508}.issubset(tx_pgns))
        rx_list = n2k_bridge.encode_pgn126464_pgn_list(1)
        self.assertEqual(rx_list[0], 1)
        self.assertEqual(len(rx_list), 1 + 3 * 3)


class TestSwitchMapping(unittest.TestCase):
    def test_channels_match_switch_service(self):
        proto_spec = importlib.util.spec_from_file_location(
            "scheiber_switch_protocol_n2k_test", ROOT / "cerbo" / "scheiber_switch_protocol.py"
        )
        proto = importlib.util.module_from_spec(proto_spec)
        import sys
        sys.modules[proto_spec.name] = proto
        proto_spec.loader.exec_module(proto)
        self.assertEqual(
            [cid for cid, _ in n2k_bridge.SWITCH_CHANNELS],
            [c.channel_id for c in proto.CHANNELS],
        )
        for cid, controllable in n2k_bridge.SWITCH_CHANNELS:
            self.assertEqual(controllable, proto.CHANNEL_BY_ID[cid].kind != proto.KIND_BILGE, cid)

    def test_refresh_reads_switchable_output_paths(self):
        bus = FakeBus({
            "/SwitchableOutput/anchor_light/State": 1,
            "/SwitchableOutput/anchor_light/Scheiber/Known": 1,
            "/SwitchableOutput/bilge_port/State": 0,
            "/SwitchableOutput/bilge_port/Scheiber/Known": 1,
            # Panel state not yet synchronised: the service publishes State=0.
            "/SwitchableOutput/lighting/State": 0,
            "/SwitchableOutput/lighting/Scheiber/Known": 0,
        })
        bridge = make_bridge(bus=bus)
        bridge.refresh_switch_states()
        self.assertEqual(bridge.switch_states[3], 1)
        self.assertEqual(bridge.switch_states[5], 0)
        self.assertIsNone(bridge.switch_states[9])  # State=0 but not known
        self.assertIsNone(bridge.switch_states[0])  # path missing -> unknown

    def test_known_signal_gates_the_published_state(self):
        bridge = make_bridge()
        with contextlib.redirect_stdout(io.StringIO()):
            bridge.on_dbus_property_change({"Value": 0}, path="/SwitchableOutput/fridge_unit/State")
            self.assertIsNone(bridge.switch_states[8])
            bridge.on_dbus_property_change({"Value": 1}, path="/SwitchableOutput/fridge_unit/Scheiber/Known")
            self.assertEqual(bridge.switch_states[8], 0)
            bridge.on_dbus_property_change({"Value": 0}, path="/SwitchableOutput/fridge_unit/Scheiber/Known")
            self.assertIsNone(bridge.switch_states[8])
        self.assertEqual(len(bridge.sock.sent()), 2)  # one 127501 per change

    def test_property_change_updates_and_publishes(self):
        bridge = make_bridge()
        bridge.switch_known[9] = True
        with contextlib.redirect_stdout(io.StringIO()):
            bridge.on_dbus_property_change({"Value": 1, "Text": "On"}, path="/SwitchableOutput/lighting/State")
            bridge.on_dbus_property_change({"Value": 1}, path="/SwitchableOutput/lighting/Auto")
            bridge.on_dbus_property_change({"Value": 1}, path="/0/State")
        self.assertEqual(bridge.switch_states[9], 1)
        sent = bridge.sock.sent()
        self.assertEqual(len(sent), 1)
        (prio, pgn, _dest, _src), payload = sent[0]
        self.assertEqual((prio, pgn, payload[0]), (3, 127501, 1))


class TestSwitchControl(unittest.TestCase):
    def setUp(self):
        self.bus = FakeBus()
        self.bridge = make_bridge(bus=self.bus)
        self.bridge.switch_states = [0] * n2k_bridge.NUM_SWITCH_CHANNELS

    def test_bank1_command_writes_switch_service(self):
        receive(self.bridge, frame(127502, 0x20, bank_payload(1, {3: 1})))
        self.assertEqual(self.bus.writes, [("/SwitchableOutput/anchor_light/State", 1)])

    def test_bank0_belongs_to_the_nac3(self):
        receive(self.bridge, frame(127502, 0x20, bank_payload(0, {3: 1})))
        self.assertEqual(self.bus.writes, [])

    def test_bilges_are_status_only(self):
        out = receive(self.bridge, frame(127502, 0x20, bank_payload(1, {5: 1, 6: 1})))
        self.assertEqual(self.bus.writes, [])
        self.assertIn("status-only channel bilge_port", out)

    def test_unchanged_and_no_change_fields_are_not_written(self):
        self.bridge.switch_states[0] = 1
        receive(self.bridge, frame(127502, 0x20, bank_payload(1, {0: 1})))
        self.assertEqual(self.bus.writes, [])


class TestIsoProtocol(unittest.TestCase):
    def test_pgn_list_reply_keeps_data_page_bit(self):
        bridge = make_bridge()
        receive(bridge, frame(59904, 0x20, struct.pack("<I", 126464)[:3], dest=bridge.addr))
        sent = bridge.sock.sent()
        self.assertTrue(sent)
        for (prio, pgn, dest, src), _data in sent:
            self.assertEqual((pgn, dest, src), (126464, 0x20, bridge.addr))

    def test_weaker_claim_on_our_address_is_answered(self):
        bridge = make_bridge()
        weaker = struct.pack("<Q", bridge.name_u64 + 1)
        receive(bridge, frame(60928, bridge.addr, weaker))
        self.assertEqual(bridge.addr, n2k_bridge.PREFERRED_ADDR)
        (ident, data), = bridge.sock.sent()
        self.assertEqual(ident[1], 60928)
        self.assertEqual(data, bridge.name_bytes)

    def test_stronger_claim_moves_us(self):
        bridge = make_bridge()
        stronger = struct.pack("<Q", bridge.name_u64 - 1)
        receive(bridge, frame(60928, bridge.addr, stronger))
        self.assertEqual(bridge.addr, n2k_bridge.PREFERRED_ADDR + 1)
        (ident, _data), = bridge.sock.sent()
        self.assertEqual((ident[1], ident[3]), (60928, bridge.addr))


class TestTransmissionHealth(unittest.TestCase):
    def test_enobufs_pauses_and_suppresses_further_transmission(self):
        sock = SendSocket(OSError(errno.ENOBUFS, "No buffer space available"))
        bridge = make_bridge(sock)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertFalse(bridge.send_can_frame(0x19F21469, bytes(8)))
            self.assertTrue(bridge.tx_paused)
            self.assertEqual(bridge.tx_pause_reason, "SocketCAN ENOBUFS")
            self.assertFalse(bridge.send_can_frame(0x0DF20D69, bytes(8)))
        self.assertEqual(len(sock.frames), 1)
        self.assertEqual(bridge.tx_skipped, 1)
        self.assertEqual(out.getvalue().count("SocketCAN ENOBUFS"), 1)

    def test_network_down_pauses_instead_of_logging_every_frame(self):
        sock = SendSocket(OSError(errno.ENETDOWN, "Network is down"))
        bridge = make_bridge(sock)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            for _ in range(10):
                bridge.send_can_frame(0x19F21469, bytes(8))
        self.assertTrue(bridge.tx_paused)
        self.assertEqual(len(sock.frames), 1)
        self.assertEqual(out.getvalue().count("Pausing"), 1)

    def test_error_passive_pauses_and_resume_reclaims_address(self):
        bridge = make_bridge()
        passive = bytes([0, n2k_bridge.CAN_ERR_CRTL_TX_PASSIVE])
        with contextlib.redirect_stdout(io.StringIO()):
            bridge.handle_can_error(n2k_bridge.CAN_ERR_FLAG | n2k_bridge.CAN_ERR_CRTL, passive)
            self.assertTrue(bridge.tx_paused)
            self.assertFalse(bridge.send_can_frame(0x19F21469, bytes(8)))
            bridge.resume_transmission("valid CAN traffic received")
        self.assertFalse(bridge.tx_paused)
        (ident, data), = bridge.sock.sent()
        self.assertEqual(ident[1], 60928)
        self.assertEqual(data, bridge.name_bytes)

    def test_enobufs_log_is_rate_limited_across_bus_flaps(self):
        bridge = make_bridge()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            bridge.pause_transmission("SocketCAN ENOBUFS")
            bridge.resume_transmission("valid CAN traffic received")
            bridge.pause_transmission("SocketCAN ENOBUFS")
        self.assertEqual(out.getvalue().count("SocketCAN ENOBUFS"), 1)

    def test_socket_error_condition_is_consumed_and_pauses(self):
        bridge = make_bridge()
        bridge.sock.so_error = errno.ENETDOWN
        with contextlib.redirect_stdout(io.StringIO()):
            keep = bridge.on_can_frame(None, GLIB.IO_ERR)
        self.assertTrue(keep)
        self.assertTrue(bridge.tx_paused)
        self.assertEqual(bridge.sock.so_error, 0)  # read, so poll stops reporting it


    def test_traffic_resume_is_rate_limited_while_sends_keep_failing(self):
        # ENOBUFS on every send while frames still arrive: no claim (and no
        # log line) per received frame.
        sock = SendSocket(OSError(errno.ENOBUFS, "No buffer space available"))
        bridge = make_bridge(sock)
        clock = [1000.0]
        traffic = frame(127250, 0x10, bytes(8))
        with unittest.mock.patch.object(n2k_bridge.time, "monotonic", lambda: clock[0]):
            with contextlib.redirect_stdout(io.StringIO()):
                bridge.pause_transmission("SocketCAN ENOBUFS")
            logs = []
            for _ in range(200):
                logs.append(receive(bridge, traffic))
                clock[0] += 0.01
            self.assertEqual(len(sock.frames), 1)
            clock[0] += n2k_bridge.RESUME_RETRY_SECONDS
            logs.append(receive(bridge, traffic))
        self.assertEqual(len(sock.frames), 2)
        self.assertEqual("".join(logs).count("Resuming"), 1)

    def test_controller_active_resumes_immediately(self):
        bridge = make_bridge()
        with contextlib.redirect_stdout(io.StringIO()):
            bridge.resume_transmission("valid CAN traffic received")  # not paused: no-op
            bridge.pause_transmission("CAN controller error-passive")
            bridge.last_resume = n2k_bridge.time.monotonic()
            bridge.handle_can_error(
                n2k_bridge.CAN_ERR_FLAG | n2k_bridge.CAN_ERR_CRTL,
                bytes([0, n2k_bridge.CAN_ERR_CRTL_ACTIVE]),
            )
        self.assertFalse(bridge.tx_paused)

    def test_unplugged_interface_exits_for_restart(self):
        for errno_value in (errno.ENODEV, errno.ENXIO):
            bridge = make_bridge(SendSocket(OSError(errno_value, "gone")))
            exits = []
            bridge.exit_for_restart = exits.append
            bridge.send_can_frame(0x19F21469, bytes(8))
            bridge.sock.so_error = errno.ENODEV
            bridge.on_can_frame(None, GLIB.IO_ERR)
            self.assertEqual(len(exits), 2, errno_value)
            self.assertFalse(bridge.tx_paused)


class TestInterfaceGuard(unittest.TestCase):
    def write(self, content):
        f = tempfile.NamedTemporaryFile("w", delete=False)
        f.write(content)
        f.close()
        return f.name

    def test_refuses_the_scheiber_interface(self):
        path = self.write("can1\n")
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            n2k_bridge.check_not_scheiber_interface("can1", path, sleep=lambda s: None)

    def test_accepts_another_interface(self):
        path = self.write("can0\n")
        self.assertEqual(
            n2k_bridge.check_not_scheiber_interface("can1", path, sleep=lambda s: None), "can0"
        )

    def test_waits_then_warns_when_unknown(self):
        now = [0.0]
        sleeps = []

        def sleep(s):
            sleeps.append(s)
            now[0] += s

        with contextlib.redirect_stdout(io.StringIO()) as out:
            result = n2k_bridge.check_not_scheiber_interface(
                "can1", "/nonexistent/scheiber-can-if", wait_seconds=5, sleep=sleep, clock=lambda: now[0]
            )
        self.assertIsNone(result)
        self.assertEqual(len(sleeps), 5)
        self.assertIn("WARNING", out.getvalue())


if __name__ == "__main__":
    unittest.main()
