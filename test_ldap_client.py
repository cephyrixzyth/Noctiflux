"""What is sent to a directory, checked against the examples of RFC 4511 and 4515 and a stand-in server."""
import socket
import threading
import unittest

import ldap_client as ldap


class LdapClientTests(unittest.TestCase):
    def test_filters(self):
        for text, expected in (
            ("(cn=Babs Jensen)", "a3 11 04 02 636e 04 0b 42616273204a656e73656e"),
            ("(uid=*)", "87 03 756964"),
            ("(!(cn=x))", "a2 09 a3 07 04 02 636e 04 01 78"),
            ("(o=univ*of*mich*)", "a4 15 04 01 6f 30 10 80 04 756e6976 81 02 6f66 81 04 6d696368"),
            ("(memberOf:1.2.3:=cn=a)", "a9 17 81 05 312e322e33 82 08 6d656d6265724f66 83 04 636e3d61"),
            ("(cn:dn:=x)", "a9 0a 82 02 636e 83 01 78 84 01 ff"),
            ("(o=Parens R Us \\28for\\29)", "a3 16 04 01 6f 04 11 506172656e7320522055732028666f7229"),
            ("(a>=1)", "a5 06 04 01 61 04 01 31"),
        ):
            with self.subTest(text):
                self.assertEqual(ldap.compile_filter(text).hex(), expected.replace(" ", ""))
        for wrong in ("", "uid=x", "(uid=x", "(uid=x))", "(&)", "(=x)", "(!(a=b)(c=d))", "(a=\\zz)", "(uid)", "(a=**)", "(" * 100):
            with self.subTest(wrong), self.assertRaises(ValueError):
                ldap.compile_filter(wrong)

    def test_a_name_cannot_change_the_filter(self):
        for name in ("*", "a)(uid=*", "a\\", "a\0", "Zoë*"):
            made = ldap.compile_filter(f"(uid={ldap.escape(name)})")
            self.assertEqual(made, ldap.pack(0xA3, ldap.pack(4, b"uid"), ldap.pack(4, name.encode())))

    def answer(self, data):
        """A connection to a server that answers the first request with this data."""
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)

        def work():
            peer, _ = server.accept()
            with peer:
                peer.recv(4096)
                peer.sendall(data)

        threading.Thread(target=work, daemon=True).start()
        con = ldap.Connection("127.0.0.1", server.getsockname()[1], timeout=3)
        self.addCleanup(con.close)
        return con

    def test_broken_answers(self):
        done = ldap.pack(0x30, ldap.number(1), ldap.pack(0x61, ldap.number(0, 10), ldap.pack(4), ldap.pack(4)))
        self.assertTrue(self.answer(done).bind("cn=a", "b"))
        for data in (b"", b"HTTP/1.1 400 Bad Request\r\n\r\n", done[:-3], b"\x30\x84\xff\xff\xff\xff", b"\x30\x80", ldap.pack(0x30, ldap.number(1)), ldap.pack(0x30, ldap.number(1), ldap.pack(0x61))):
            with self.subTest(data), self.assertRaises(OSError):
                self.answer(data).bind("cn=a", "b")


if __name__ == "__main__":
    unittest.main()
