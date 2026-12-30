import random
import unittest

import form_data

BOUNDARY = b"--x"


def body(*parts):
    return b"".join(b"--" + BOUNDARY + b"\r\n" + b"".join(line + b"\r\n" for line in headers) + b"\r\n" + content + b"\r\n" for headers, content in parts) + b"--" + BOUNDARY + b"--\r\n"


def read(raw, sizes=None):
    parts = []
    reader = form_data.Reader(BOUNDARY, lambda headers: parts.append([headers, bytearray(), False]), lambda data: parts[-1][1].extend(data), lambda: parts[-1].__setitem__(2, True))
    while raw:
        size = sizes() if sizes else len(raw)
        reader.feed(raw[:size])
        raw = raw[size:]
    return reader.finished, [(headers, bytes(content), ended) for headers, content, ended in parts]


class FormDataTests(unittest.TestCase):
    def test_any_cut_gives_the_same_parts(self):
        chance = random.Random(4)
        contents = [b"", b"\r\n", b"\r\n----", b"\r", b"\r\n\r\n", b"--" + BOUNDARY, b"\r\n--" + BOUNDARY[:-1], b"\r\n--" + BOUNDARY + b"-y\r\n--" + BOUNDARY + b"  z", b"\r\r\n\r\n--\r", chance.randbytes(5000)]
        contents += [content for content in (b"".join(chance.choice((b"\r", b"\n", b"-", b"x", b"\r\n--")) for _ in range(40)) for _ in range(300)) if b"\r\n--" + BOUNDARY not in content]
        raw = body(*(([b"Content-Disposition: form-data; name=a", b"X-Y:z "], content) for content in contents), ([], b"plain"))
        wanted = [([(b"content-disposition", b"form-data; name=a"), (b"x-y", b"z")], content, True) for content in contents] + [([], b"plain", True)]
        self.assertEqual(read(raw), (True, wanted))
        self.assertEqual(read(raw, lambda: 1), (True, wanted))
        for _ in range(20):
            self.assertEqual(read(raw, lambda: chance.randint(1, 90)), (True, wanted))
        self.assertEqual(read(b"\r\n" + raw + b"rest after the end")[0], True)
        self.assertEqual(read(raw.replace(b"\r\nContent", b" \t\r\nContent"), lambda: 1), (True, wanted))
        self.assertFalse(read(raw[:-5])[0])

    def test_broken_forms(self):
        for raw in (b"hello", b"--y\r\n", b"----xy", b"----x\r\nno colon\r\n\r\n", b"----x\r\nbad name: x\r\n\r\n", b"----x\r\nA:" + b"b" * 20000, b"----x" + b" " * 2000, b"----x-y"):
            for sizes in (None, lambda: 7):
                with self.assertRaises(form_data.FormError, msg=raw[:30]):
                    read(raw, sizes)

    def test_header_options(self):
        for header, wanted in (
            ('Form-Data; name="a b"; filename="C:\\dir\\x \\"y\\".mkv"', (b"form-data", {b"name": b"a b", b"filename": b'x "y".mkv'})),
            ("form-data; name=a;filename=\"x;y=z.txt\"", (b"form-data", {b"name": b"a", b"filename": b"x;y=z.txt"})),
            ("form-data; name=f; filename=\"a.txt\"; filename*=UTF-8''%C3%A4%20b.txt", (b"form-data", {b"name": b"f", b"filename": "ä b.txt".encode()})),
            (b"multipart/form-data; Boundary=abc", (b"multipart/form-data", {b"boundary": b"abc"})),
            ("form-data; name=\"\"", (b"form-data", {b"name": b""})), ("", (b"", {})), (";;;", (b"", {})), ("a; b", (b"a", {})),
        ):
            self.assertEqual(form_data.options(header), wanted)


if __name__ == "__main__":
    unittest.main()
