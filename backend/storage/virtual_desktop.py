import os
import re
import json
import uuid
import mimetypes
from datetime import datetime
from typing import List, Dict, Optional, Any, Tuple

import structlog
from backend.config.settings import settings

logger = structlog.get_logger(__name__)

BASE_STORAGE_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "storage", "virtual_desktop")
CATEGORIES = ["images", "documents", "code", "exports"]

# Per-user storage quotas (bytes)
QUOTA_BY_ROLE = {
    "guest": 500 * 1024 * 1024,          # 500 MB
    "user": 2 * 1024 * 1024 * 1024,      # 2 GB
    "google": 2 * 1024 * 1024 * 1024,    # 2 GB
    "owner": 10 * 1024 * 1024 * 1024,    # 10 GB
    "admin": 10 * 1024 * 1024 * 1024,    # 10 GB
}


class VirtualDesktopManager:
    """
    Manages user-isolated Virtual Desktop files and metadata.
    Uses Cloudflare R2 (S3-compatible) when configured, with automatic
    local disk fallback (storing relative paths only) for offline dev.
    """

    def __init__(self, storage_dir: str = BASE_STORAGE_DIR):
        self.storage_dir = storage_dir
        self._s3_client = None
        self._ensure_local_base()

    def _ensure_local_base(self):
        os.makedirs(self.storage_dir, exist_ok=True)

    @staticmethod
    def sanitize_user_id(user_id: Optional[str]) -> str:
        uid = (user_id or "default_user").strip()
        uid = re.sub(r"[^a-zA-Z0-9._@-]", "_", uid)
        uid = uid.strip(".") or "default_user"
        return uid[:64]

    @staticmethod
    def resolve_user_role(user_id: Optional[str] = None) -> str:
        """
        Resolve a user's storage role strictly server-side so callers cannot spoof quotas.
        Phase 2 auth will plug authenticated user records in here.
        """
        uid = VirtualDesktopManager.sanitize_user_id(user_id)
        owner_ids = {
            s.strip()
            for s in os.getenv("AURA_OWNER_USER_IDS", "").split(",")
            if s.strip()
        }
        if owner_ids and uid in owner_ids:
            return "owner"
        return "guest"

    @staticmethod
    def get_quota_bytes(role: Optional[str] = None) -> int:
        return QUOTA_BY_ROLE.get((role or "guest").lower(), QUOTA_BY_ROLE["guest"])

    @property
    def is_r2_configured(self) -> bool:
        return bool(
            settings.R2_BUCKET_NAME
            and settings.R2_ENDPOINT_URL
            and settings.R2_ACCESS_KEY_ID
            and settings.R2_SECRET_ACCESS_KEY
        )

    def _get_s3(self):
        if not self.is_r2_configured:
            return None
        if self._s3_client is None:
            import boto3
            from botocore.config import Config
            self._s3_client = boto3.client(
                "s3",
                endpoint_url=settings.R2_ENDPOINT_URL,
                aws_access_key_id=settings.R2_ACCESS_KEY_ID,
                aws_secret_access_key=settings.R2_SECRET_ACCESS_KEY,
                region_name="auto",
                config=Config(signature_version="s3v4"),
            )
        return self._s3_client

    def _user_local_dir(self, user_id: str) -> str:
        uid = self.sanitize_user_id(user_id)
        udir = os.path.join(self.storage_dir, "users", uid)
        os.makedirs(udir, exist_ok=True)
        for cat in CATEGORIES:
            os.makedirs(os.path.join(udir, cat), exist_ok=True)
        return udir

    def _r2_index_key(self, user_id: str) -> str:
        uid = self.sanitize_user_id(user_id)
        return f"users/{uid}/desktop_index.json"

    def _load_index(self, user_id: str = "default_user") -> List[Dict[str, Any]]:
        uid = self.sanitize_user_id(user_id)
        s3 = self._get_s3()
        if s3:
            try:
                resp = s3.get_object(Bucket=settings.R2_BUCKET_NAME, Key=self._r2_index_key(uid))
                return json.loads(resp["Body"].read().decode("utf-8"))
            except s3.exceptions.NoSuchKey:
                return []
            except Exception as e:
                err_code = getattr(e, "response", {}).get("Error", {}).get("Code", "")
                if err_code in ("NoSuchKey", "404"):
                    return []
                logger.warning("R2 index load error, checking local fallback", error=str(e), user_id=uid)

        index_file = os.path.join(self._user_local_dir(uid), "desktop_index.json")
        if os.path.exists(index_file):
            try:
                with open(index_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as e:
                logger.warning("Local index load error", error=str(e), user_id=uid)

        # Fallback for legacy global desktop_index.json on default_user
        if uid == "default_user":
            legacy_index = os.path.join(self.storage_dir, "desktop_index.json")
            if os.path.exists(legacy_index):
                try:
                    with open(legacy_index, "r", encoding="utf-8") as f:
                        return json.load(f)
                except Exception as e:
                    logger.warning("Legacy index load error", error=str(e))
        return []

    def _save_index(self, items: List[Dict[str, Any]], user_id: str = "default_user"):
        uid = self.sanitize_user_id(user_id)
        payload = json.dumps(items, indent=2, ensure_ascii=False).encode("utf-8")
        s3 = self._get_s3()
        if s3:
            try:
                s3.put_object(
                    Bucket=settings.R2_BUCKET_NAME,
                    Key=self._r2_index_key(uid),
                    Body=payload,
                    ContentType="application/json",
                )
                return
            except Exception as e:
                logger.warning("R2 index save failed, saving locally", error=str(e), user_id=uid)

        index_file = os.path.join(self._user_local_dir(uid), "desktop_index.json")
        with open(index_file, "wb") as f:
            f.write(payload)

    def get_storage_stats(self, user_id: str = "default_user", role: Optional[str] = None) -> Dict[str, Any]:
        resolved_role = role if role is not None else self.resolve_user_role(user_id)
        items = self._load_index(user_id)
        used = sum(int(item.get("size_bytes", 0)) for item in items)
        return {
            "user_id": self.sanitize_user_id(user_id),
            "used_bytes": used,
            "quota_bytes": self.get_quota_bytes(resolved_role),
            "file_count": len(items),
            "backend": "r2" if self.is_r2_configured else "local",
        }

    def save_file(
        self,
        file_name: str,
        content_bytes: bytes,
        category: str = "documents",
        source_tool: str = "AURA_OS",
        metadata: Optional[Dict[str, Any]] = None,
        user_id: str = "default_user",
        role: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Save a file into the user's isolated Virtual Desktop (R2 or local fallback)."""
        if category not in CATEGORIES:
            category = "documents"

        uid = self.sanitize_user_id(user_id)
        resolved_role = role if role is not None else self.resolve_user_role(uid)
        index = self._load_index(uid)
        used_bytes = sum(int(item.get("size_bytes", 0)) for item in index)
        quota_bytes = self.get_quota_bytes(resolved_role)

        if used_bytes + len(content_bytes) > quota_bytes:
            raise ValueError(
                f"Storage quota exceeded ({used_bytes // (1024 * 1024)} MB used of "
                f"{quota_bytes // (1024 * 1024)} MB limit)."
            )

        file_id = str(uuid.uuid4())[:8]
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        base, ext = os.path.splitext(file_name)
        if not ext:
            ext = ".png" if category == "images" else ".txt"

        safe_base = re.sub(r"[^a-zA-Z0-9._-]", "_", base)[:50] or "file"
        saved_filename = f"{timestamp}_{file_id}_{safe_base}{ext}"
        rel_path = f"users/{uid}/{category}/{saved_filename}"
        content_type = mimetypes.guess_type(file_name)[0] or (
            "image/png" if category == "images" else "application/octet-stream"
        )

        storage_backend = "local"
        s3 = self._get_s3()
        if s3:
            try:
                s3.put_object(
                    Bucket=settings.R2_BUCKET_NAME,
                    Key=rel_path,
                    Body=content_bytes,
                    ContentType=content_type,
                )
                storage_backend = "r2"
                logger.info("Saved file to Cloudflare R2", key=rel_path, size=len(content_bytes), user_id=uid)
            except Exception as e:
                logger.warning("R2 upload failed, falling back to local disk", error=str(e), key=rel_path)

        if storage_backend == "local":
            udir = self._user_local_dir(uid)
            full_path = os.path.join(udir, category, saved_filename)
            with open(full_path, "wb") as f:
                f.write(content_bytes)

        file_record = {
            "id": file_id,
            "user_id": uid,
            "name": file_name,
            "filename": saved_filename,
            "category": category,
            "r2_key": rel_path,
            "relative_url": f"/api/desktop/file/{file_id}?user_id={uid}",
            "size_bytes": len(content_bytes),
            "created_at": datetime.now().isoformat(),
            "source_tool": source_tool,
            "storage_backend": storage_backend,
            "metadata": metadata or {},
        }

        index.insert(0, file_record)
        self._save_index(index, uid)
        return file_record

    def list_files(
        self,
        category: Optional[str] = None,
        search: Optional[str] = None,
        user_id: str = "default_user",
    ) -> List[Dict[str, Any]]:
        index = self._load_index(user_id)
        filtered = []
        for item in index:
            if category and category != "all" and item.get("category") != category:
                continue
            if search:
                q = search.lower()
                if q not in item.get("name", "").lower() and q not in item.get("source_tool", "").lower():
                    continue
            filtered.append(item)
        return filtered

    def get_file_record(self, file_id: str, user_id: str = "default_user") -> Optional[Dict[str, Any]]:
        index = self._load_index(user_id)
        for item in index:
            if item.get("id") == file_id:
                return item
        return None

    def get_file_bytes(self, file_id: str, user_id: str = "default_user") -> Optional[Tuple[bytes, Dict[str, Any]]]:
        record = self.get_file_record(file_id, user_id)
        if not record:
            return None

        r2_key = record.get("r2_key")
        if record.get("storage_backend") == "r2" and r2_key:
            s3 = self._get_s3()
            if s3:
                try:
                    resp = s3.get_object(Bucket=settings.R2_BUCKET_NAME, Key=r2_key)
                    return resp["Body"].read(), record
                except Exception as e:
                    logger.warning("Failed to fetch file from R2", error=str(e), key=r2_key)

        # Fallback to local disk (relative key first, legacy path second)
        local_candidates = []
        if r2_key:
            local_candidates.append(os.path.join(self.storage_dir, *r2_key.split("/")))
        if record.get("path"):
            local_candidates.append(record["path"])

        for cand in local_candidates:
            if cand and os.path.exists(cand):
                with open(cand, "rb") as f:
                    return f.read(), record
        return None

    def delete_file(self, file_id: str, user_id: str = "default_user") -> bool:
        uid = self.sanitize_user_id(user_id)
        index = self._load_index(uid)
        new_index = []
        deleted = False

        for item in index:
            if item.get("id") == file_id:
                r2_key = item.get("r2_key")
                if item.get("storage_backend") == "r2" and r2_key:
                    s3 = self._get_s3()
                    if not s3:
                        logger.warning("R2 client unavailable during delete, keeping index entry", key=r2_key)
                        return False
                    try:
                        s3.delete_object(Bucket=settings.R2_BUCKET_NAME, Key=r2_key)
                    except Exception as e:
                        err_code = getattr(e, "response", {}).get("Error", {}).get("Code", "")
                        if err_code not in ("NoSuchKey", "404"):
                            logger.warning("R2 delete failed, keeping index entry", error=str(e), key=r2_key)
                            return False
                # Remove local file if present
                local_candidates = []
                if r2_key:
                    local_candidates.append(os.path.join(self.storage_dir, *r2_key.split("/")))
                if item.get("path"):
                    local_candidates.append(item["path"])
                for cand in local_candidates:
                    if cand and os.path.exists(cand):
                        try:
                            os.remove(cand)
                        except Exception as e:
                            logger.warning("Local file delete failed", error=str(e), path=cand)
                deleted = True
            else:
                new_index.append(item)

        if deleted:
            self._save_index(new_index, uid)
        return deleted


# Singleton instance
desktop_manager = VirtualDesktopManager()
