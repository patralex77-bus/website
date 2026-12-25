from __future__ import annotations

import uuid
import os
import mimetypes
import re
from functools import lru_cache
from io import BytesIO
from flask import abort, send_file
from botocore.exceptions import ClientError, BotoCoreError
import boto3
from botocore.config import Config
from pathlib import Path
from werkzeug.datastructures import FileStorage
from werkzeug.utils import secure_filename
from flask import current_app


def allowed_file(filename: str) -> bool:
    if "." not in filename:
        return False
    ext = filename.rsplit(".", 1)[1].lower()
    return ext in current_app.config["ALLOWED_IMAGE_EXTENSIONS"]


def save_uploaded_image(file: FileStorage | None) -> tuple[str | None, str | None]:
    if not file or not file.filename:
        return None, None

    if not allowed_file(file.filename):
        raise ValueError("Unsupported file type. Allowed: jpg, jpeg, png, webp, gif.")

    original_name = secure_filename(file.filename)
    suffix = Path(original_name).suffix.lower()
    filename = f"{uuid.uuid4().hex}{suffix}"

    upload_dir = Path(current_app.config["UPLOAD_FOLDER"])
    upload_dir.mkdir(parents=True, exist_ok=True)

    full_path = upload_dir / filename
    if r2_enabled():
        try:
            r2_client().upload_fileobj(file.stream, bucket(), f"uploads/{filename}",
                ExtraArgs={"ContentType": mimetypes.guess_type(filename)[0] or "application/octet-stream"})
        except (ClientError, BotoCoreError):
            current_app.logger.exception("R2 upload failed")
            raise ValueError("Bild konnte nicht gespeichert werden. Bitte erneut versuchen.")
    else:
        file.save(full_path)

    return f"uploads/{filename}", original_name

def bucket():
    return os.environ.get("R2_BUCKET_NAME", "")

def r2_enabled():
    return bool(bucket())

@lru_cache(maxsize=1)
def r2_client():
    return boto3.client("s3", endpoint_url=os.environ["R2_ENDPOINT_URL"],
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        region_name=os.environ.get("R2_REGION", "auto"),
        config=Config(signature_version="s3v4", connect_timeout=5, read_timeout=15, retries={"max_attempts": 2}))

def missing_object(exc):
    return str(exc.response.get("Error", {}).get("Code")) in {"404", "NoSuchKey", "NotFound"}

def media_exists(key):
    if not key or not key.startswith("uploads/") or not r2_enabled():
        return False
    try:
        r2_client().head_object(Bucket=bucket(), Key=key)
        return True
    except ClientError as exc:
        if missing_object(exc):
            return False
        raise

def serve_upload(filename):
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+", filename) or filename in {".", ".."}:
        abort(404)
    key = "uploads/" + filename
    local = Path(current_app.config["UPLOAD_FOLDER"]) / filename
    if r2_enabled():
        try:
            obj = r2_client().get_object(Bucket=bucket(), Key=key)
            with obj["Body"] as body:
                data = body.read()
            return send_file(BytesIO(data), mimetype=mimetypes.guess_type(filename)[0] or "application/octet-stream",
                download_name=filename, max_age=86400)
        except ClientError as exc:
            if not missing_object(exc):
                current_app.logger.exception("R2 read failed")
                abort(503)
        except BotoCoreError:
            current_app.logger.exception("R2 connection failed")
            abort(503)
    if local.is_file():
        return send_file(local, max_age=86400)
    abort(404)
