import importlib.util
import errno
import struct
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BRIDGE_PATH = ROOT / "cerbo" / "nmea2000_bridge.py"
spec = importlib.util.spec_from_file_location("nmea2000_bridge", BRIDGE_PATH)
n2k_bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(n2k_bridge)


def test_build_name_u64():
    uniq_id = 1380393
    mfg_code = 358
    name = n2k_bridge.build_name_u64(uniq_id, mfg_code, 0, 140, 30, 0, 4)
    
    raw = struct.pack("<Q", name)
    assert len(raw) == 8
    
    assert (name & 0x1FFFFF) == uniq_id
    assert ((name >> 21) & 0x7FF) == mfg_code
    assert ((name >> 40) & 0xFF) == 140
    assert ((name >> 49) & 0x7F) == 30
    assert ((name >> 63) & 0x01) == 1


def test_encode_pgn127508_battery():
    payload = n2k_bridge.encode_pgn127508_battery(1, 13.3, 42)
    assert len(payload) == 8
    dec_inst, dec_v, dec_cur, dec_temp, dec_seq = struct.unpack("<BHHHB", payload)
    assert dec_inst == 1
    assert dec_v == 1330
    assert dec_cur == 0x7FFF
    assert dec_temp == 0xFFFF
    assert dec_seq == 42


def test_encode_pgn127501_switch_bank():
    switch_states = [0] * n2k_bridge.NUM_SWITCH_CHANNELS
    switch_states[0] = 1 # Anchor
    switch_states[1] = 0 # Nav
    switch_states[2] = 1 # Steaming
    switch_states[7] = 1 # Water Pump
    
    payload = n2k_bridge.encode_pgn127501_switch_bank(switch_states, 0)
    assert len(payload) == 8
    assert payload[0] == 0x00 # Bank 0
    assert payload[1] == 0b00010001 # ch0=01, ch1=00, ch2=01, ch3=00
    assert payload[2] == 0b01000000 # ch4=00, ch5=00, ch6=00, ch7=01


def test_decode_pgn127502_switch_control():
    payload = bytes([0x00, 0xF1, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF])
    bank_inst, commands = n2k_bridge.decode_pgn127502_switch_control(payload)
    
    assert bank_inst == 0
    assert commands[0] == 1 # Turn ON
    assert commands[1] == 0 # Turn OFF
    assert commands[2] == 3 # No-op
    assert commands[3] == 3 # No-op
    assert commands[7] == 3 # No-op


def test_encode_pgn126996_product_info():
    payload = n2k_bridge.encode_pgn126996_product_info("Scheiber Gateway", "v2.0", "Cerbo GX", "HQ123")
    assert len(payload) == 134
    n2k_ver, prod_code = struct.unpack("<HH", payload[:4])
    assert n2k_ver == 2101
    assert prod_code == 358
    assert payload[4:20].decode("ascii").strip() == "Scheiber Gateway"


def test_encode_pgn126998_config_info():
    payload = n2k_bridge.encode_pgn126998_config_info("Starter Batteries", "Digital Switching", "Victron")
    assert len(payload) > 0

def test_encode_pgn126464_pgn_list():
    tx_list = n2k_bridge.encode_pgn126464_pgn_list(0)
    assert tx_list[0] == 0
    assert len(tx_list) == 1 + 8 * 3
    tx_pgns = {
        tx_list[i] | (tx_list[i + 1] << 8) | (tx_list[i + 2] << 16)
        for i in range(1, len(tx_list), 3)
    }
    assert 127505 not in tx_pgns
    assert {127501, 127508}.issubset(tx_pgns)
    
    rx_list = n2k_bridge.encode_pgn126464_pgn_list(1)
    assert rx_list[0] == 1
    assert len(rx_list) == 1 + 3 * 3


class SendSocket:
    def __init__(self, send_error=None):
        self.send_error = send_error
        self.frames = []

    def send(self, frame):
        self.frames.append(frame)
        if self.send_error is not None:
            raise self.send_error
        return len(frame)


def bridge_for_tx_test(sock):
    bridge = n2k_bridge.Nmea2000Bridge.__new__(n2k_bridge.Nmea2000Bridge)
    bridge.sock = sock
    bridge.iface = "can1"
    bridge.tx_paused = False
    bridge.tx_paused_since = None
    bridge.tx_pause_reason = None
    bridge.tx_skipped = 0
    bridge.last_enobufs_log = float("-inf")
    return bridge


def test_enobufs_pauses_and_suppresses_further_transmission(capsys):
    sock = SendSocket(OSError(errno.ENOBUFS, "No buffer space available"))
    bridge = bridge_for_tx_test(sock)

    assert bridge.send_can_frame(0x19F21469, bytes(8)) is False
    assert bridge.tx_paused is True
    assert bridge.tx_pause_reason == "SocketCAN ENOBUFS"
    assert len(sock.frames) == 1

    assert bridge.send_can_frame(0x0DF20D69, bytes(8)) is False
    assert len(sock.frames) == 1
    assert bridge.tx_skipped == 1
    assert capsys.readouterr().out.count("SocketCAN ENOBUFS") == 1


def test_error_passive_pauses_and_valid_traffic_resumes():
    sock = SendSocket()
    bridge = bridge_for_tx_test(sock)
    passive = bytes([0, n2k_bridge.CAN_ERR_CRTL_TX_PASSIVE])

    bridge.handle_can_error(n2k_bridge.CAN_ERR_FLAG | n2k_bridge.CAN_ERR_CRTL, passive)
    assert bridge.tx_paused is True
    assert bridge.send_can_frame(0x19F21469, bytes(8)) is False
    assert len(sock.frames) == 0

    bridge.resume_transmission("valid CAN traffic received")
    assert bridge.tx_paused is False
    assert bridge.send_can_frame(0x19F21469, bytes(8)) is True
    assert len(sock.frames) == 1


def test_enobufs_log_is_rate_limited_across_bus_flaps(capsys):
    bridge = bridge_for_tx_test(SendSocket())

    bridge.pause_transmission("SocketCAN ENOBUFS")
    bridge.resume_transmission("valid CAN traffic received")
    bridge.pause_transmission("SocketCAN ENOBUFS")

    assert capsys.readouterr().out.count("SocketCAN ENOBUFS") == 1
