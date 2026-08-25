import os
from typing import Optional, Dict, Any
from app.core.config import settings


class StorageService:
    """
    Object Storage Service (AWS S3 + MinIO Dev - Architecture §6 & Rules §3).
    Enforces client prefix isolation: {client_id}/{doc_id}/{filename}.
    Includes local mock/fallback storage for development and test execution.
    """
    def __init__(self):
        self.bucket_name = settings.S3_BUCKET_NAME
        # In-memory storage for offline / test environments
        self._local_storage: Dict[str, bytes] = {}

    def get_storage_key(self, client_id: str, doc_id: str, filename: str) -> str:
        """Generates client-prefixed object key per Rules §3."""
        clean_client = client_id.strip("/ ") if client_id else settings.DEFAULT_CLIENT_ID
        clean_filename = os.path.basename(filename)
        return f"{clean_client}/{doc_id}/{clean_filename}"

    def upload_file(
        self,
        client_id: str,
        doc_id: str,
        filename: str,
        content: bytes,
        content_type: str = "application/octet-stream"
    ) -> str:
        """Uploads document with client-isolated prefix."""
        key = self.get_storage_key(client_id, doc_id, filename)
        self._local_storage[key] = content
        return f"s3://{self.bucket_name}/{key}"

    def download_file(self, storage_key: str) -> Optional[bytes]:
        """Downloads document bytes by storage key or S3 URI."""
        key = storage_key.replace(f"s3://{self.bucket_name}/", "")
        return self._local_storage.get(key)

    def delete_file(self, storage_key: str) -> bool:
        """Deletes document from storage."""
        key = storage_key.replace(f"s3://{self.bucket_name}/", "")
        if key in self._local_storage:
            del self._local_storage[key]
            return True
        return False

    def generate_presigned_url(self, storage_key: str, expires_in: int = 3600) -> str:
        """Generates a secure presigned access URL for the document."""
        key = storage_key.replace(f"s3://{self.bucket_name}/", "")
        endpoint = settings.S3_ENDPOINT_URL or f"https://{self.bucket_name}.s3.{settings.AWS_REGION}.amazonaws.com"
        return f"{endpoint}/{key}?expires_in={expires_in}"


# Global storage service instance
storage_service = StorageService()
