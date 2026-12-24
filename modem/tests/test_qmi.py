import struct
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, call, patch

from modem.outbound import OutboundError, OutboundUnknown
from modem.qmi import ProtocolError, ResponseTimeout, WMS, open_wms


class Proxy:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.pending = bytearray()
        self.sent = []

    def sendall(self, frame):
        self.sent.append(frame.hex())
        self.pending.extend(bytes.fromhex(next(self.replies)))

    def settimeout(self, timeout):
        pass

    def recv(self, size):
        count = min(size, 3)
        chunk = self.pending[:count]
        del self.pending[:count]
        return chunk


def response(service, cid, tx, msg, fields, *, flags=None):
    if flags is None:
        flags = 2 if service else 1
    fields = bytes.fromhex(fields)
    layout = "<BHHH" if service else "<BBHH"
    body = struct.pack(layout, flags, tx, msg, len(fields)) + fields
    return (struct.pack("<BHBBB", 1, len(body) + 5, 128, service, cid) + body).hex()


READY = b"QMI1 READY\n"
SUCCESS = "02040000000000"
OPEN = [
    response(0, 0, 1, 0xFF00, SUCCESS),
    response(0, 0, 2, 0x22, SUCCESS + "0102000507"),
    response(5, 7, 3, 0x33, SUCCESS + "010600010000000101"),
]


class QMITests(unittest.TestCase):
    def test_bridge_startup_has_its_own_default_timeout(self):
        ssh = Mock()
        channel = ssh.get_transport().open_session.return_value
        channel.recv.side_effect = [b"QMI1 ", b"READY\n"]
        channel.recv_stderr_ready.return_value = False
        with (
            patch("modem.qmi._BRIDGE") as bridge,
            patch("modem.qmi.command_deadline", return_value=nullcontext(135)) as deadline,
            patch("modem.qmi.time") as clock,
            patch("modem.qmi.WMS") as wms,
        ):
            bridge.read_bytes.return_value = b"bridge"
            clock.monotonic.side_effect = [100, 103, 106]
            with open_wms(ssh, 15, "/dev/ttyUSB2"):
                deadline.assert_called_once_with(channel, 35)
                ssh.get_transport().open_session.assert_called_once_with(timeout=35)
                self.assertEqual(channel.settimeout.call_args_list, [call(35), call(32), call(29)])
                self.assertEqual(channel.recv.call_args_list, [call(len(READY)), call(6)])
                channel.sendall.assert_called_once_with(b"bridge")
                wms.assert_called_once_with(channel, 15, attempt=1)

    def test_slow_marker_cannot_extend_the_upload_deadline(self):
        ssh = Mock()
        channel = ssh.get_transport().open_session.return_value
        channel.recv.return_value = b"Q"
        channel.recv_stderr_ready.return_value = False
        with (
            patch("modem.qmi._BRIDGE") as bridge,
            patch("modem.qmi.command_deadline", return_value=nullcontext(135)),
            patch("modem.qmi.time") as clock,
            patch("modem.qmi.WMS") as wms,
        ):
            bridge.read_bytes.return_value = b"bridge"
            clock.monotonic.side_effect = [100, 134, 135]
            with self.assertRaises(TimeoutError), open_wms(ssh, 15, "/dev/ttyUSB2"):
                self.fail("Bridge startup exceeded its deadline")
        channel.recv.assert_called_once_with(len(READY))
        channel.sendall.assert_called_once_with(b"bridge")
        channel.close.assert_called_once()
        wms.assert_not_called()

    def test_protocol_frames_allocation_registration_submission_and_release(self):
        channel = Proxy(OPEN + [
            response(5, 7, 0, 1, "", flags=4)
            + response(5, 7, 4, 0x20, SUCCESS + "0102003412"),
            response(0, 0, 5, 0x23, SUCCESS),
        ])
        wms = WMS(channel, 1)
        wms.open()
        self.assertEqual(wms.send(bytes.fromhex("0001"), False), "4660")
        wms.close()
        self.assertEqual(channel.sent, [
            "011b00000000000100ff1000010d002f6465762f6364632d77646d30",
            "010f0000000000022200040001010005",
            "010c0000050700030033000000",
            "01180000050700040020000c00010500060200000113010000",
            "0110000000000005230005000102000507",
        ])

    def test_dms_get_msisdn(self):
        channel = Proxy(OPEN + [
            response(0, 0, 4, 0x22, SUCCESS + "0102000206"),
            response(2, 6, 5, 0x24, SUCCESS + "010b00" + b"15550102003".hex()),
        ])
        wms = WMS(channel, 1)
        wms.open()
        self.assertEqual(wms.subscriber_number(), "+15550102003")

    def test_result_classification_and_explicit_ims_true(self):
        for reply, error in [
            (response(5, 7, 4, 0x20, "02040001003800"), OutboundError),
            (response(5, 7, 4, 0x20, "02040001002f00"), OutboundUnknown),
            (response(5, 7, 4, 0x20, "02040000000000" + "01010005"), OutboundUnknown),
            (response(5, 7, 4, 0x20, "02010000"), OutboundUnknown),
            ("", OutboundUnknown),
        ]:
            with self.subTest(reply=reply):
                channel = Proxy(OPEN + [reply])
                wms = WMS(channel, 1)
                wms.open()
                with self.assertRaises(error):
                    wms.send(b"\x01", True)
                self.assertEqual(len(channel.sent), 4)
                self.assertTrue(channel.sent[-1].endswith("13010001"))

    def test_missing_optional_message_reference_is_accepted(self):
        channel = Proxy(OPEN + [response(5, 7, 4, 0x20, SUCCESS)])
        wms = WMS(channel, 1)
        wms.open()
        self.assertEqual(wms.send(b"\x01", True), "")


class SessionTests(unittest.TestCase):
    def test_ctl_release_after_more_than_255_transactions(self):
        channel = Proxy([response(0, 0, 2, 0x23, SUCCESS)])
        wms = WMS(channel, 1)
        wms.transaction = 256
        wms.clients[5] = 7
        wms.close()
        self.assertEqual(channel.sent, ["0110000000000002230005000102000507"])

    def test_partial_frames_and_send_timeouts_are_not_modem_silence(self):
        for chunks, send_error, expected in [
            ([TimeoutError()], None, ResponseTimeout),
            ([b""], None, EOFError),
            ([b"\1", TimeoutError()], None, ProtocolError),
            ([b"\1", b""], None, ProtocolError),
            ([b"\1", ConnectionResetError()], None, ProtocolError),
            ([], TimeoutError(), TimeoutError),
        ]:
            with self.subTest(chunks=chunks, send_error=send_error):
                channel = Mock()
                channel.sendall.side_effect = send_error
                channel.recv.side_effect = chunks
                wms = WMS(channel, 1)
                wms.clients[2] = 6
                with self.assertRaises(expected) as failure:
                    wms.request(2, 0x2D)
                self.assertIs(type(failure.exception), expected)

    def test_ussd_indication_is_scoped_to_the_current_voice_client_and_request(self):
        channel = Proxy([
            response(9, 8, 0, 0x3E, "01010002", flags=4)
            + response(9, 7, 0, 0x3E, "01010001", flags=4)
            + response(9, 7, 1, 0x3A, SUCCESS),
            response(9, 7, 2, 0x3C, SUCCESS),
        ])
        wms = WMS(channel, 1)
        wms.clients[9] = 7
        wms.request(9, 0x3A)
        self.assertEqual(wms.indications, [(9, 0x3E, {1: b"\1"})])
        wms.request(9, 0x3C)
        self.assertEqual(wms.indications, [])
