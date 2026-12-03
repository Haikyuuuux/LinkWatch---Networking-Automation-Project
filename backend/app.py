"""NetPilot application factory.  Run:  python -m backend.app"""
import logging
import os

from flask import Flask

from .api import bp
from .config import Config
from .drivers import simulator
from .services import config_watch, inventory


def create_app():
    app = Flask(__name__, template_folder=str(Config.FRONTEND_DIR / "templates"),
                static_folder=str(Config.FRONTEND_DIR / "static"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    Config.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    app.register_blueprint(bp)
    if Config.MODE == "simulation":
        simulator.init_simulation(inventory.devices())
    return app


if __name__ == "__main__":
    application = create_app()
    if not Config.DEBUG or os.getenv("WERKZEUG_RUN_MAIN") == "true":
        config_watch.start()
    print(f"NetPilot running in {Config.MODE.upper()} mode on http://{Config.HOST}:{Config.PORT}")
    application.run(host=Config.HOST, port=Config.PORT, debug=Config.DEBUG)
