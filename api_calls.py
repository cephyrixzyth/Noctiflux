"""Run a route of the signed API inside the server, without a network request."""
import json


class Refused(ValueError):
    def __init__(self, text, code):
        super().__init__(text)
        self.code = code



class NoRoute(Refused, AttributeError):
    """An answer of another kind. Also an AttributeError, because routes ask for optional parts of a request."""


class Call:
    """What the routes read from a request, and where their answer goes."""

    def __init__(self, method, path, address, actor):
        self.command, self.path, self.client_address = method, path, (address, 0)
        self.audit_actor, self.headers = actor, {}
        self.code, self.kind, self.body = None, None, b""

    def reply(self, data, kind="application/json", code=200, etag=None, headers=None):
        self.code, self.kind = code, kind
        self.body = data if isinstance(data, bytes) else data

    def send_error(self, code, message=None):
        self.reply({"error": message or "Refused"}, code=code)

    def __getattr__(self, name):
        raise NoRoute("This answer is a file. Fetch it from the signed API", 400)


def run(con, method, path, body=None, *, data, wake, db, address="127.0.0.1", actor=("Signed API", "api"), **more):
    """The answer as Python values or text. A refusal is raised as Refused."""
    import public_api

    call = Call(method, path, address, actor)
    raw = json.dumps(body).encode() if body is not None else b""
    public_api.dispatch(call, con, path.partition("?")[0], raw, data=data, wake=wake, db=db, **more)
    answer = call.body
    if isinstance(answer, bytes):
        answer = answer.decode("utf-8", "replace") if answer else None
        if answer and (call.kind or "").startswith("application/json"):
            answer = json.loads(answer)
    if call.code is None or call.code >= 400:
        raise Refused(answer.get("error", "Refused") if isinstance(answer, dict) else str(answer or "Refused"), call.code or 500)
    return answer
