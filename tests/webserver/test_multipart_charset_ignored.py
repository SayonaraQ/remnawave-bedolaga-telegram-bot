"""CVE-2026-155725: the multipart parser must not decode fields with a client-chosen codec.

starlette < 1.11.0 took `charset` from Content-Type, so `charset=punycode` made one
unauthenticated upload burn minutes of quadratic CPU on the event loop. Guards the pin
in pyproject.toml against being lowered by an upstream merge.
"""

import asyncio

from starlette.requests import Request


def _parse_form(content_type: str, body: bytes):
    async def receive():
        return {'type': 'http.request', 'body': body, 'more_body': False}

    async def run():
        request = Request(
            {'type': 'http', 'method': 'POST', 'headers': [(b'content-type', content_type.encode())]},
            receive,
        )
        return await request.form()

    return asyncio.run(run())


def test_multipart_fields_are_utf8_whatever_charset_the_client_names():
    value = '9' * 200 + ' тест'
    body = b'--abc\r\nContent-Disposition: form-data; name="media_type"\r\n\r\n' + value.encode() + b'\r\n--abc--\r\n'

    form = _parse_form('multipart/form-data; charset=punycode; boundary=abc', body)

    assert form['media_type'] == value
