"""SPX500 Automation Flask entrypoint."""
from flask import Flask

import db
import notifier
from routes_api import api_bp
from routes_panel import panel_bp


def create_app() -> Flask:
    db.init_db()
    notifier.start_heartbeat_monitor()
    application = Flask(__name__)
    application.register_blueprint(api_bp)
    application.register_blueprint(panel_bp)
    return application


app = create_app()
