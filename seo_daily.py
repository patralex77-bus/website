from run import app
from app.utils.seo_monitor import daily
if __name__ == "__main__":
    with app.test_request_context(base_url="https://austria-express.eu"):
        daily()
