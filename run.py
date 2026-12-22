from werkzeug.serving import WSGIRequestHandler

from app import config
from app.web import create_app


class PrivateHandler(WSGIRequestHandler):
    def log(self, type: str, message: str, *args: object) -> None:
        # The OAuth callback URL can contain a single-use authorization code.
        pass


if __name__ == "__main__":
    app = create_app()
    print(f"افتح http://localhost:{config.PORT}/ في متصفحك.", flush=True)
    try:
        app.run(host=config.HOST, port=config.PORT, threaded=True, debug=False,
                use_reloader=False, request_handler=PrivateHandler)
    except PermissionError:
        raise SystemExit(f"تعذّر فتح المنفذ المحلي {config.PORT}. تحقّق من صلاحيات الشبكة.") from None
    finally:
        app.extensions["worker"].close()
