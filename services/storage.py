"""Object storage abstraction for AWS S3 / Cloudflare R2 with local fallback."""
import os
from werkzeug.utils import secure_filename

UPLOAD_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "uploads")

def save_blueprint_file(file_storage) -> dict:
    filename = secure_filename(file_storage.filename or "blueprint.bin")
    bucket = os.getenv("S3_BUCKET", "").strip()
    endpoint = os.getenv("S3_ENDPOINT_URL", "").strip() or None
    if bucket:
        try:
            import boto3
            s3 = boto3.client(
                "s3",
                endpoint_url=endpoint,
                aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID"),
                aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY"),
            )
            key = f"blueprints/{filename}"
            s3.upload_fileobj(file_storage, bucket, key)
            return {"storage": "s3_r2", "key": key, "url": f"{endpoint or ''}/{bucket}/{key}".strip("/")}
        except Exception:
            pass
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    path = os.path.join(UPLOAD_DIR, filename)
    file_storage.save(path)
    return {"storage": "local", "key": filename, "url": f"/uploads/{filename}"}
