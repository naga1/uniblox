import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "dev-only-change-me")
DEBUG = os.environ.get("DJANGO_DEBUG", "0") == "1"
ALLOWED_HOSTS = ["*"]

INSTALLED_APPS = ["rest_framework", "store"]
MIDDLEWARE = ["django.middleware.common.CommonMiddleware"]
ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

# No Django ORM: all persistence goes through pymongo (store/db.py).
DATABASES = {}

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [],
    "DEFAULT_PERMISSION_CLASSES": [],
    "UNAUTHENTICATED_USER": None,
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PARSER_CLASSES": ["rest_framework.parsers.JSONParser"],
    "EXCEPTION_HANDLER": "store.errors.exception_handler",
}

MONGODB_URI = os.environ.get("MONGODB_URI", "")
MONGODB_DB = os.environ.get("MONGODB_DB", "uniblox_store")

COUPON_NTH_ORDER = int(os.environ.get("COUPON_NTH_ORDER", "5"))
COUPON_DISCOUNT_PERCENT = int(os.environ.get("COUPON_DISCOUNT_PERCENT", "10"))
if COUPON_NTH_ORDER < 1 or not (1 <= COUPON_DISCOUNT_PERCENT <= 100):
    raise RuntimeError("COUPON_NTH_ORDER must be >= 1 and COUPON_DISCOUNT_PERCENT in 1..100")

USE_TZ = True
TIME_ZONE = "UTC"
APPEND_SLASH = False
