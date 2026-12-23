"""The moves of a finished video on the graphics card, through ONNX Runtime and DirectML, which Studio brings for Windows.

A small network takes a picture of the film and gives back the part that shows, in the size of the video. It is written
here byte by byte, because the package that writes such networks is big and not needed for anything else.
"""

import numpy as np
import onnxruntime as ort

FLOAT, BYTE, LONG = 1, 2, 7
NEAR = 2  # Of 255. Two processors may round differently, but never more than this.


def _number(n):
    out = b""
    while n > 127:
        out, n = out + bytes([n & 127 | 128]), n >> 7
    return out + bytes([n])


def _int(field, value):
    return _number(field << 3) + _number(value)


def _put(field, *data):
    data = b"".join(d.encode() if isinstance(d, str) else d for d in data)
    return _number(field << 3 | 2) + _number(len(data)) + data


def _node(kind, takes, gives, **settings):
    parts = [_put(1, name) for name in takes.split()] + [_put(2, gives), _put(4, kind)]
    for name, value in settings.items():
        text = isinstance(value, str)
        parts.append(_put(5, _put(1, name), _put(4, value) if text else _int(3, value), _int(20, 3 if text else 2)))
    return _put(1, *parts)


def _values(name, data, kind):
    return _put(5, *(_int(1, n) for n in data.shape), _int(2, kind), _put(8, name), _put(9, data.tobytes()))


def _port(field, name, kind, shape):
    sizes = [_put(1, _int(1, n)) for n in shape]
    return _put(field, _put(1, name), _put(2, _put(1, _int(1, kind), _put(2, *sizes))))


def network(size, fit):
    """Each pixel is the mean of four points of the film. More in one step comes out wrong on some cards."""
    graph = [_values("quarter", np.float32(.25), FLOAT), _values("half", np.float32(.5), FLOAT)]
    graph += [_port(11, name, FLOAT, (1,)) for name in ("part", "x", "y")]
    for plane, layers, less in (("light", 1, 1), ("colour", 2, 2)):
        (wide, high), (w, h) = ((a // less, b // less) for a, b in (size, fit))
        graph += [_port(11, plane, BYTE, (1, layers, high, wide)), _port(12, plane + "_out", BYTE, (1, layers, h, w)),
                  _values(plane + "_shape", np.int64([1, h, w, 1]), LONG), _node("Cast", plane, plane + "_f", to=FLOAT)]
        points = []
        for right in (.25, .75):
            for down in (.25, .75):
                name = f"{plane}_{len(points)}"
                for axis, n, by, shape in (("x", w, right, (1, 1, -1, 1)), ("y", h, down, (1, -1, 1, 1))):
                    line = ((np.arange(n) + by) * 2 / n - 1).astype(np.float32).reshape(shape)  # From -1 to 1.
                    graph += [_values(f"{name}{axis}0", line, FLOAT), _node("Mul", f"{name}{axis}0 part", f"{name}{axis}1"),
                              _node("Add", f"{name}{axis}1 {axis}", f"{name}{axis}2"),
                              _node("Expand", f"{name}{axis}2 {plane}_shape", name + axis)]
                graph += [_node("Concat", f"{name}x {name}y", name + "_where", axis=3),
                          _node("GridSample", f"{plane}_f {name}_where", name, mode="bilinear", padding_mode="border", align_corners=0)]
                points.append(name)
        graph += [_node("Sum", " ".join(points), plane + "_sum"), _node("Mul", plane + "_sum quarter", plane + "_mean"),
                  _node("Add", plane + "_mean half", plane + "_round"), _node("Cast", plane + "_round", plane + "_out", to=BYTE)]
    return _int(1, 8) + _put(7, *graph, _put(2, "moves")) + _put(8, _put(1, ""), _int(2, 16))


class Card:
    """Raises an error if this PC has no card that makes the same pictures as the processor."""

    def __init__(self, size, fit, providers=("DmlExecutionProvider",)):
        self.size, self.fit = size, fit
        self.session = self._session(providers)
        if self.session.get_providers()[0] != providers[0]:
            raise RuntimeError("No graphics card")
        data = np.random.default_rng(0).integers(0, 256, size[0] * size[1] * 3 // 2, np.uint8)
        data[:data.size // 2] = np.repeat(data[:data.size // 32 + 1], 16)[:data.size // 2]  # Coarse and fine.
        right, self.session = self.session, self._session(["CPUExecutionProvider"])
        wanted = self.move(data, 1.37, (.4, .6))
        self.session = right
        if any(np.abs(a.astype(np.int16) - b).max() > NEAR for a, b in zip(self.move(data, 1.37, (.4, .6)), wanted)):
            raise RuntimeError("The graphics card gives other pictures")

    def _session(self, providers):
        options = ort.SessionOptions()
        options.enable_mem_pattern = False  # DirectML asks for these two.
        options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        options.log_severity_level = 4
        return ort.InferenceSession(network(self.size, self.fit), options, providers=list(providers))

    def move(self, data, zoom, aim):
        """One picture as FFmpeg writes it (yuv420p), moved in like cover_plan.edges(): its light and its colours."""
        wide, high = self.size
        x, y = (np.float32([(2 * a - 1) * (1 - 1 / zoom)]) for a in aim)
        return self.session.run(None, {
            "light": data[:wide * high].reshape(1, 1, high, wide), "colour": data[wide * high:].reshape(1, 2, high // 2, wide // 2),
            "part": np.float32([1 / zoom]), "x": x, "y": y})
