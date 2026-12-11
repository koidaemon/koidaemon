# Copyright (c) 2026 Matt H
#
# SPDX-License-Identifier: MIT

import contextlib
import io
import socket
import threading
import time

import pytest

from koidaemon import websocket
from koidaemon.websocket import WebSocket, WebSocketError, WebSocketTimeout

from fake_kvmd import FakeKVMD

HEADERS = {"X-KVMD-User": "admin", "X-KVMD-Passwd": "secret"}


def test_accept_key():
    # The example in RFC 6455, section 1.3.
    assert websocket.accept_key("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="


@pytest.mark.parametrize("length", [0, 5, 125, 126, 65535, 65536])
@pytest.mark.parametrize("mask", [None, b"\x01\x02\x03\x04"])
def test_frames_round_trip(length, mask):
    payload = bytes(index % 251 for index in range(length))
    frame = websocket.encode_frame(websocket.OPCODE_PING, payload, mask)
    assert websocket.read_frame(io.BytesIO(frame)) == (websocket.OPCODE_PING, payload)


def test_masked_frames_hide_the_payload():
    frame = websocket.encode_frame(0x1, b"hello", mask=b"\xff\xff\xff\xff")
    assert b"hello" not in frame


def test_a_short_frame():
    frame = websocket.encode_frame(0x1, b"hello")
    with pytest.raises(WebSocketError, match="closed"):
        websocket.read_frame(io.BytesIO(frame[:-1]))


@pytest.fixture
def kvmd():
    with FakeKVMD() as fake:
        yield fake


def ws_url(kvmd, query="stream=1"):
    return kvmd.url.replace("http", "ws", 1) + "/api/ws?" + query


def wait_for(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_connection_is_held_open_until_closed(kvmd):
    with WebSocket(ws_url(kvmd), HEADERS):
        assert kvmd.watchers == 1
        assert kvmd.streaming
    wait_for(lambda: kvmd.watchers == 0)


def test_pings_are_answered(kvmd):
    with WebSocket(ws_url(kvmd), HEADERS):
        wait_for(lambda: kvmd.pongs)
    assert kvmd.pongs == [b"still there?"]


def test_the_headers_are_sent(kvmd):
    with WebSocket(ws_url(kvmd), HEADERS):
        pass
    (request,) = kvmd.calls("ws")
    assert request.headers["X-KVMD-User"] == "admin"
    assert request.query == {"stream": "1"}


def test_refused(kvmd):
    with pytest.raises(WebSocketError, match="HTTP 401") as raised:
        WebSocket(ws_url(kvmd), {"X-KVMD-User": "admin"}).open()
    assert raised.value.status == 401


def test_nothing_listening():
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    with pytest.raises(WebSocketError, match="cannot connect"):
        WebSocket("ws://127.0.0.1:%d/" % port).open()


def serve_once(answer: bytes):
    """A server that answers one connection with answer, then hangs up."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def serve():
        connection, _ = listener.accept()
        with connection:
            connection.recv(4096)
            connection.sendall(answer)
        listener.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return "ws://127.0.0.1:%d/" % listener.getsockname()[1], thread


def test_a_wrong_accept_key():
    url, thread = serve_once(b"HTTP/1.1 101 Switching Protocols\r\n"
                             b"Sec-WebSocket-Accept: wrong\r\n\r\n")
    with pytest.raises(WebSocketError, match="did not accept"):
        WebSocket(url).open()
    thread.join()


def test_not_http():
    url, thread = serve_once(b"SSH-2.0-OpenSSH\r\n")
    with pytest.raises(WebSocketError, match="did not answer with HTTP"):
        WebSocket(url).open()
    thread.join()


def test_closing_twice(kvmd):
    connection = WebSocket(ws_url(kvmd), HEADERS)
    connection.open()
    connection.close()
    connection.close()


def serve_websocket(reply_to_close_after):
    """A WebSocket server for one client, which answers the client's close
    frame after reply_to_close_after seconds, or never if it is None."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def serve():
        connection, _ = listener.accept()
        with connection:
            stream = connection.makefile("rb")
            key = None
            while True:
                line = stream.readline().decode()
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
                if line in ("\r\n", ""):
                    break
            connection.sendall(("HTTP/1.1 101 Switching Protocols\r\n"
                                "Sec-WebSocket-Accept: %s\r\n\r\n"
                                % websocket.accept_key(key)).encode())
            opcode, payload = websocket.read_frame(stream)
            assert opcode == websocket.OPCODE_CLOSE
            if reply_to_close_after is None:
                time.sleep(1)
                return
            time.sleep(reply_to_close_after)
            connection.sendall(websocket.encode_frame(websocket.OPCODE_CLOSE, payload))
        listener.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return "ws://127.0.0.1:%d/" % listener.getsockname()[1]


def test_close_waits_for_the_server():
    # So that the server has seen the client leave when close() returns.
    connection = WebSocket(serve_websocket(reply_to_close_after=0.3))
    connection.open()
    start = time.monotonic()
    connection.close()
    assert time.monotonic() - start >= 0.3


def test_close_gives_up_on_a_silent_server(monkeypatch):
    monkeypatch.setattr(websocket, "CLOSE_WAIT", 0.2)
    connection = WebSocket(serve_websocket(reply_to_close_after=None))
    connection.open()
    start = time.monotonic()
    connection.close()
    assert time.monotonic() - start < 0.9


@pytest.mark.parametrize("length", [0, 1, 3, 4, 5, 1000, 2 * 1024 * 1024 + 3])
def test_apply_mask_matches_byte_by_byte(length):
    payload = bytes(index % 253 for index in range(length))
    mask = b"\x9a\x01\xff\x42"
    expected = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
    assert websocket.apply_mask(payload, mask) == expected


def test_frames_say_whether_they_end_a_message():
    frame = websocket.encode_frame(websocket.OPCODE_BINARY, b"abc")
    assert websocket.read_frame_parts(io.BytesIO(frame)) == (True, websocket.OPCODE_BINARY, b"abc")
    unfinished = bytes([frame[0] & 0x7F]) + frame[1:]
    assert websocket.read_frame_parts(io.BytesIO(unfinished))[0] is False


def serve(frames):
    """A WebSocket server for one client that sends frames, then answers
    each message with "echo " and its contents, split over two frames,
    until the client closes."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def run():
        connection, _ = listener.accept()
        with connection, contextlib.suppress(OSError, websocket.WebSocketError):
            stream = connection.makefile("rb")
            key = None
            while True:
                line = stream.readline().decode()
                if line.lower().startswith("sec-websocket-key:"):
                    key = line.split(":", 1)[1].strip()
                if line in ("\r\n", ""):
                    break
            connection.sendall(("HTTP/1.1 101 Switching Protocols\r\n"
                                "Sec-WebSocket-Accept: %s\r\n\r\n"
                                % websocket.accept_key(key)).encode())
            for frame in frames:
                connection.sendall(frame)
            while True:
                opcode, payload = websocket.read_frame(stream)
                if opcode == websocket.OPCODE_PONG:
                    continue
                if opcode == websocket.OPCODE_CLOSE:
                    connection.sendall(websocket.encode_frame(websocket.OPCODE_CLOSE, payload))
                    break
                reply = b"echo " + payload
                half = len(reply) // 2
                first = websocket.encode_frame(opcode, reply[:half])
                connection.sendall(bytes([first[0] & 0x7F]) + first[1:])
                connection.sendall(websocket.encode_frame(websocket.OPCODE_CONTINUATION,
                                                          reply[half:]))
        listener.close()

    threading.Thread(target=run, daemon=True).start()
    return "ws://127.0.0.1:%d/" % listener.getsockname()[1]


def test_messages_are_passed_on_whole():
    # Go's coder/websocket, which a JetKVM uses, sends each message as a
    # frame that is not final and an empty final continuation.
    frames = [
        b"\x01\x05hello" + b"\x80\x00",
        websocket.encode_frame(websocket.OPCODE_PING, b"?"),
        websocket.encode_frame(websocket.OPCODE_BINARY, b"\x00\x01"),
        b"\x01\x03one" + websocket.encode_frame(websocket.OPCODE_PING) + b"\x80\x03two",
    ]
    received = []
    with WebSocket(serve(frames), on_message=received.append) as connection:
        connection.send_text("hi")
        wait_for(lambda: len(received) == 4)
    assert received == ["hello", b"\x00\x01", "onetwo", "echo hi"]


def test_binary_messages_both_ways():
    payload = bytes(range(256)) * 300
    with WebSocket(serve([]), keep_messages=True) as connection:
        connection.send_binary(payload)
        assert connection.receive(timeout=5) == b"echo " + payload


def test_receive_times_out():
    with WebSocket(serve([]), keep_messages=True) as connection:
        with pytest.raises(WebSocketTimeout, match="sent nothing"):
            connection.receive(timeout=0.1)
        # The connection is still open.
        connection.send_text("hi")
        assert connection.receive(timeout=5) == "echo hi"


def test_messages_are_dropped_unless_kept():
    with WebSocket(serve([])) as connection:
        connection.send_binary(b"abc")
        with pytest.raises(WebSocketError, match="sent nothing"):
            connection.receive(timeout=0.3)


def test_a_failing_handler_does_not_stop_the_reader(caplog):
    def handle(message):
        raise RuntimeError("oops")

    with WebSocket(serve([]), on_message=handle, keep_messages=True) as connection:
        connection.send_text("one")
        assert connection.receive(timeout=5) == "echo one"
        connection.send_text("two")
        assert connection.receive(timeout=5) == "echo two"
    assert "handling a message failed" in caplog.text


def test_receive_after_the_end():
    connection = WebSocket(serve([]), keep_messages=True)
    connection.open()
    connection.close()
    with pytest.raises(WebSocketError, match="closed") as raised:
        connection.receive(timeout=1)
    assert not isinstance(raised.value, WebSocketTimeout)


def test_sending_after_the_end():
    connection = WebSocket(serve([]))
    connection.open()
    connection.close()
    with pytest.raises(WebSocketError, match="closed"):
        connection.send_text("late")
