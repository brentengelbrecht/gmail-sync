"""A corpus of awkward MIME messages for comparing how two versions of the server cut messages
into parts (BODY[n], BODY[n.MIME], BODY[n.HEADER], BODY[n.TEXT], BODYSTRUCTURE).

corpus() -> list of (name, raw bytes). Standard library only.
"""
CRLF = b"\r\n"


def msg(headers, body=b"", eol=CRLF, sep=True):
    """headers: list of 'Name: value' strings (folded values may contain the eol themselves)."""
    out = eol.join(h.encode() if isinstance(h, str) else h for h in headers) + eol
    return out + (eol if sep else b"") + body


def part(ctype, body=b"", extra=(), eol=CRLF, headers=True):
    hs = ([f"Content-Type: {ctype}"] if ctype else []) + list(extra)
    if not headers:
        return eol + body
    return msg(hs, body, eol)


def multipart(subtype, boundary, parts, eol=CRLF, preamble=b"", epilogue=b"", close=True,
              final_eol=True, extra=()):
    """A whole message with a multipart/<subtype> body."""
    head = msg(["From: a@example.com", "To: b@example.com", "Subject: mp " + subtype,
                "Date: Wed, 17 Jul 2024 02:44:25 -0700", "Message-ID: <mp@example.com>",
                "MIME-Version: 1.0", f'Content-Type: multipart/{subtype}; boundary="{boundary}"',
                *extra], b"", eol)
    return head + body_of(subtype, boundary, parts, eol, preamble, epilogue, close, final_eol)


def body_of(subtype, boundary, parts, eol=CRLF, preamble=b"", epilogue=b"", close=True,
            final_eol=True):
    b = boundary.encode()
    out = preamble
    for p in parts:
        out += b"--" + b + eol + p + eol
    if close:
        out += b"--" + b + b"--" + (eol if final_eol else b"") + epilogue
    return out


def text(body, charset="utf-8", cte=None, eol=CRLF):
    hs = [f"Content-Type: text/plain; charset={charset}"] + ([f"Content-Transfer-Encoding: {cte}"] if cte else [])
    return msg(hs, body, eol)


def b64(n, eol=CRLF):
    line = b"QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVowMTIzNDU2Nzg5QUJDREVGR0hJSktMTU5PUFFSU1RV"
    return eol.join([line] * n) + eol


def attachment(name, n=2, eol=CRLF):
    return msg([f'Content-Type: application/octet-stream; name="{name}"',
                f'Content-Disposition: attachment; filename="{name}"',
                "Content-Transfer-Encoding: base64"], b64(n, eol), eol)


def simple(headers_extra=(), body=b"hello world", eol=CRLF):
    return msg(["From: a@example.com", "To: b@example.com", "Subject: simple",
                "Date: Wed, 17 Jul 2024 02:44:25 -0700", "Message-ID: <s@example.com>",
                "MIME-Version: 1.0", "Content-Type: text/plain; charset=utf-8", *headers_extra],
               body + eol, eol)


def embedded(inner, extra=()):
    return msg(["Content-Type: message/rfc822", "Content-Disposition: attachment", *extra], inner)


def corpus():
    c = []
    add = lambda name, raw: c.append((name, raw))
    inner_text = simple(body=b"inner text")
    inner_multi = multipart("alternative", "IN", [text(b"inner plain" + CRLF), part("text/html", b"<p>inner</p>")])
    add("plain", simple())
    add("plain-no-final-newline", simple().rstrip(b"\r\n"))
    add("plain-empty-body", simple(body=b"").replace(b"\r\n\r\n\r\n", b"\r\n\r\n"))
    add("headers-only-no-blank-line", b"From: a@example.com\r\nSubject: no body separator")
    add("plain-8bit-body-and-headers", msg(["From: =?utf-8?q?J=C3=BCrgen?= <j@example.com>", "Subject: caf\xc3\xa9 raw 8bit".encode("latin-1").decode("latin-1"),
                                           "Content-Type: text/plain; charset=utf-8"], "caf\u00e9 \u00fcber\r\n".encode()))
    add("plain-lf-only", simple(eol=b"\n"))
    add("plain-mixed-line-endings", b"From: a@example.com\nSubject: mixed\r\nContent-Type: text/plain\n\r\nline1\nline2\r\nline3\n")
    add("plain-leading-blank-line", b"\r\nSubject: starts with a blank line\r\n\r\nbody\r\n")
    add("mixed-basic", multipart("mixed", "BND", [text(b"hello" + CRLF), attachment("a.bin")]))
    add("mixed-three-parts", multipart("mixed", "BND", [text(b"one" + CRLF), attachment("a.bin", 1), attachment("b.bin", 3)]))
    add("alternative", multipart("alternative", "ALT", [text(b"plain" + CRLF), part("text/html; charset=utf-8", b"<b>html</b>" + CRLF)]))
    add("nested-mixed-alternative", multipart("mixed", "OUT", [
        msg(["Content-Type: multipart/alternative; boundary=IN"], body_of("alternative", "IN", [text(b"p" + CRLF), part("text/html", b"<i>h</i>")])),
        attachment("c.bin")]))
    add("preamble-and-epilogue", multipart("mixed", "BND", [text(b"hello" + CRLF)], preamble=b"This is a multi-part message.\r\n\r\n", epilogue=b"epilogue line\r\nmore\r\n"))
    add("missing-closing-boundary", multipart("mixed", "BND", [text(b"hello" + CRLF), attachment("a.bin", 1)], close=False))
    add("no-newline-after-closing-boundary", multipart("mixed", "BND", [text(b"hello" + CRLF)], final_eol=False))
    add("mixed-lf-only", multipart("mixed", "BND", [text(b"hello\n", eol=b"\n"), attachment("a.bin", 2, b"\n")], eol=b"\n"))
    add("mixed-bare-lf-body-crlf-headers", multipart("mixed", "BND", [msg(["Content-Type: text/plain"], b"lf body\nsecond\n")]))
    add("8bit-parts", multipart("mixed", "BND", [msg(["Content-Type: text/plain; charset=iso-8859-1", "Content-Transfer-Encoding: 8bit"], b"caf\xe9 d\xe9j\xe0\r\n"),
                                                 msg(["Content-Type: text/plain; charset=utf-8"], "naïve ✓\r\n".encode())]))
    add("empty-parts", multipart("mixed", "BND", [part("text/plain", b""), part("application/octet-stream", b"", headers=True), text(b"after" + CRLF)]))
    add("part-without-headers", multipart("mixed", "BND", [part(None, b"no headers at all" + CRLF, headers=False), text(b"x" + CRLF)]))
    add("part-body-ends-with-blank-lines", multipart("mixed", "BND", [text(b"trailing blanks" + CRLF + CRLF + CRLF), text(b"y" + CRLF)]))
    add("digest-default-rfc822", multipart("digest", "DG", [
        b"\r\n" + inner_text.rstrip(b"\r\n"), b"\r\n" + simple(body=b"second digest item").rstrip(b"\r\n")]))
    add("digest-explicit-text", multipart("digest", "DG", [text(b"explicit text in a digest" + CRLF)]))
    add("rfc822-attachment-multipart-inside", multipart("mixed", "BND", [text(b"see attached" + CRLF), embedded(inner_multi)]))
    add("rfc822-attachment-single-part-inside", multipart("mixed", "BND", [text(b"fwd" + CRLF), embedded(inner_text)]))
    add("rfc822-top-level", msg(["From: a@example.com", "Subject: wrapper", "MIME-Version: 1.0", "Content-Type: message/rfc822"], inner_multi))
    add("rfc822-inside-rfc822-inside-rfc822", multipart("mixed", "BND", [embedded(multipart("mixed", "L2", [text(b"level2" + CRLF), embedded(simple(body=b"level 3 body"))]))]))
    add("rfc822-empty-body", multipart("mixed", "BND", [text(b"x" + CRLF), msg(["Content-Type: message/rfc822"], b"")]))
    add("rfc822-without-final-newline", multipart("mixed", "BND", [embedded(simple().rstrip(b"\r\n"))]))
    add("hundreds-of-parts", multipart("mixed", "BND", [text(b"part %d" % i + CRLF) for i in range(300)]))
    add("quoted-boundary-with-specials", multipart("mixed", "=_Part_1.2+3/x", [text(b"special" + CRLF)]))
    add("boundary-prefix-trap", multipart("mixed", "B", [text(b"--BB is not a delimiter" + CRLF + b"--B-x neither" + CRLF + b" --B nor this" + CRLF), text(b"second" + CRLF)]))
    add("delimiter-with-trailing-whitespace", b"".join([
        msg(["From: a@example.com", 'Content-Type: multipart/mixed; boundary="W"'], b""),
        b"--W  \t\r\n", text(b"ws one" + CRLF), b"\r\n--W \r\n", text(b"ws two" + CRLF), b"\r\n--W--  \r\n"]))
    add("multipart-without-boundary-parameter", msg(["From: a@example.com", "Content-Type: multipart/mixed"], b"just text, no boundary\r\n"))
    add("multipart-boundary-never-appears", msg(["From: a@example.com", 'Content-Type: multipart/mixed; boundary="NONE"'], b"body without any delimiter\r\n"))
    add("related-with-cid", multipart("related", "REL", [part("text/html", b'<img src="cid:x">' + CRLF), msg(["Content-Type: image/png", "Content-ID: <x>", "Content-Transfer-Encoding: base64"], b64(1))]))
    add("quoted-printable-and-base64-text", multipart("alternative", "QP", [text(b"caf=C3=A9=\r\n tail" + CRLF, cte="quoted-printable"), text(b64(2), cte="base64")]))
    add("report-delivery-status", multipart("report", "RPT", [text(b"Delivery failed" + CRLF), msg(["Content-Type: message/delivery-status"], b"Reporting-MTA: dns; example.com\r\n\r\nFinal-Recipient: rfc822; x@example.com\r\nAction: failed\r\n"), embedded(simple())]))
    add("folded-content-type-header", msg(["From: a@example.com", "MIME-Version: 1.0", 'Content-Type: multipart/mixed;\r\n boundary="FOLD"'],
                                         body_of("mixed", "FOLD", [text(b"folded" + CRLF)])))
    add("rfc2231-filename-and-disposition", multipart("mixed", "BND", [msg(["Content-Type: application/pdf; name*=utf-8''r%C3%A9sum%C3%A9.pdf", "Content-Disposition: attachment; filename*=utf-8''r%C3%A9sum%C3%A9.pdf", "Content-Transfer-Encoding: base64"], b64(1))]))
    add("blank-line-only-part", multipart("mixed", "BND", [CRLF, text(b"after blank" + CRLF)]))
    add("only-closing-delimiter", multipart("mixed", "BND", []))
    add("nested-deeper-than-the-limit", _deep(130))
    add("nested-depth-10", _deep(10))
    add("text-with-fake-delimiter-in-singlepart", msg(["From: a@example.com", "Content-Type: text/plain"], b"--BND\r\nnot multipart\r\n--BND--\r\n"))
    return c


def _deep(n):
    inner = text(b"deepest" + CRLF)
    for i in range(n):
        inner = msg([f'Content-Type: multipart/mixed; boundary="D{i}"'], body_of("mixed", f"D{i}", [inner]))
    return msg(["From: a@example.com", "MIME-Version: 1.0"] + [h for h in inner.split(b"\r\n\r\n", 1)[0].decode().split("\r\n")], inner.split(b"\r\n\r\n", 1)[1])


def section_names():
    """Every section specifier worth asking about: depth up to 3, the part kinds, a few misses."""
    names = ["", "HEADER", "TEXT", "MIME"]
    for p in ("1", "2", "3", "4", "300", "1.1", "1.2", "2.1", "2.2", "2.3", "3.1", "1.1.1", "1.1.2",
              "2.1.1", "2.1.2", "2.2.1", "2.2.2", "1.2.1", "1.1.1.1", "9", "9.1"):
        names.append(p)
        for kind in ("MIME", "HEADER", "TEXT"):
            names.append(f"{p}.{kind}")
    return names


# ---------------------------------------------------------------------------------------------
# Random well-formed messages whose structure is known from the way they were built.
# ---------------------------------------------------------------------------------------------
def generate(rnd, max_depth=3):
    """(raw bytes, expected) for a random well-formed message.

    expected is a dict: {'header': bytes, 'body': bytes, 'children': [...] | None,
    'embedded': dict | None}, giving the exact bytes the scanner must report for each entity.
    Line endings are CRLF or LF for the whole message; bodies contain tricky lines (text that
    starts with '--', empty lines, no trailing newline), 8-bit bytes, preambles and epilogues.
    """
    eol = rnd.choice([b"\r\n", b"\r\n", b"\n"])
    counter = [0]

    def uid():
        counter[0] += 1
        return counter[0]

    def text_body():
        lines = []
        for _ in range(rnd.randint(0, 5)):
            lines.append(rnd.choice([b"plain line", b"", b"--not-a-delimiter", b"-- sig", b"caf\xe9 d\xe9j\xe0",
                                     b" --B" + b"x", b"x" * rnd.randint(1, 90), b"--BND" + b"1x"]))
        body = eol.join(lines)
        if lines and rnd.random() < 0.6:
            body += eol
        return body

    def make(depth, as_message):
        kind = rnd.choice(["leaf", "leaf", "multi", "rfc822"] if depth < max_depth else ["leaf"])
        n = uid()
        base = [b"X-Id: %d" % n]
        if kind == "leaf":
            ctype = rnd.choice([b"text/plain", b"text/html; charset=utf-8", b"application/octet-stream", None])
            hs = ([b"Content-Type: " + ctype] if ctype else []) + base
            header = eol.join(hs) + eol + eol
            body = text_body()
            return header + body, dict(header=header, body=body, children=None, embedded=None)
        if kind == "multi":
            boundary = b"BND%d" % n
            sub = rnd.choice([b"mixed", b"alternative", b"related"])
            hs = [b'Content-Type: multipart/' + sub + b'; boundary="' + boundary + b'"'] + base
            header = eol.join(hs) + eol + eol
            kids = [make(depth + 1, False) for _ in range(rnd.randint(1, 4))]
            pre = rnd.choice([b"", b"", b"preamble text" + eol + eol, b"--" + boundary + b"x" + eol])
            body = pre
            for raw_k, _ in kids:
                body += b"--" + boundary + rnd.choice([b"", b"", b" \t"]) + eol + raw_k + eol
            body += b"--" + boundary + b"--" + rnd.choice([b"", eol, eol + b"epilogue" + eol])
            return header + body, dict(header=header, body=body, children=[e for _, e in kids], embedded=None)
        # an attached message
        header = eol.join([b"Content-Type: message/rfc822"] + base) + eol + eol
        inner_raw, inner = make_message(depth + 1)
        return header + inner_raw, dict(header=header, body=inner_raw, children=None, embedded=inner)

    def make_message(depth):
        raw, exp = make(depth, True)
        # a message needs its own headers: wrap leaf/multi entities so they start with From:
        hs = b"From: g@example.com" + eol + b"Subject: generated" + eol
        raw = hs + raw
        exp = dict(exp, header=hs + exp["header"])
        return raw, exp

    return make_message(0)
